"""Read-only Kanban API core (DESIGN §6.7, M3.2 / FM-32a.2).

This module is the only place the dedicated kanban tools will read board state from.
It is deliberately small and closed:

* **No Hermes code is imported.** ``hermes_cli.kanban_db.connect()`` is a *writer*
  (it can back up, repair and migrate); importing it would make a monitoring read
  mutate a board. Every read goes through :mod:`hermes_fleetwatch.core.sqlite_ro`,
  whose tier ladder is the only code allowed to copy files or create temp dirs.
* **No connection is cached.** One board is opened once per public call and closed
  before it returns, so a cursor is the only state that crosses calls. That state is
  opaque, versioned and bound to the scope it was issued for.
* **Reads are not snapshot-isolated.** A keyset cursor is stable in sort order but a
  concurrent writer can add a row *behind* it (never returned) or update a row in
  place (returned with newer fields). ``Page.revision`` is the watermark observed for
  the page so a caller can notice that the board moved.

Tier choice (measured, FACT-SHEET-M3.2.md §4):

* Callers choose with ``prefer``. The default (``"ro"``) keeps the M3.2 ladder below;
  the MCP kanban tools pass ``"copy"`` because their contract says a read must create
  nothing beside the board (FM-32a.4.1).
* ``prefer="copy"`` → the private copy tier, always. No live handle of any kind is
  opened, so no ``-shm`` is created in the board directory; the copy carries the
  ``-wal`` and sees a live writer's committed rows.
* ``prefer="ro"`` with a ``-wal`` sidecar present → direct ``mode=ro``. A read-only
  open lets SQLite create the ``-shm`` sidecar itself; Hermes sanctions that, and the
  board file is untouched.
* ``prefer="ro"`` with no ``-wal`` (quiescent board) → the private copy tier. A bare
  ``mode=ro`` open of a quiescent WAL database fails with ``unable to open database
  file`` (SQLITE_CANTOPEN), so the copy trio is read instead. The copy creates nothing
  in the board directory.
* ``immutable=1`` is never used: it ignores an un-checkpointed WAL and would hide
  rows that are already committed.

Pagination follows DESIGN §5.9: a ``+1`` probe row decides ``has_more``, the next
cursor anchors at the last *delivered* row, and a cursor whose anchor disappeared —
or whose scope/filter fingerprint does not match the call — is
``E_CURSOR_INVALID`` (never a silent reposition). Cursor payloads use the grammar
``{v,k,h,b,s,a,d,f}`` (kind, home, board, task, anchor, direction, filter hash),
a deliberate variant of the session cursor's ``{v,k,p,s,a,d,f,q}``: kanban scope is
board+task, not profile+query, so the ``p``/``q``/``w`` fields do not apply.

Error boundaries are uniform: an open failure *and* a query-time ``sqlite3.Error``
(a lock/I-O fault on a handle that opened, or a malformed page) are both mapped to
:class:`KanbanError`. Lock/absence text (``database is locked``, ``disk I/O error``,
``unable to open database file``) is ``E_LOCK_ABSENT_RO_FAIL`` (state
``unreachable``); anything else at query time is ``E_PARSE`` (state ``unknown``),
with the SQLite exception text quoted in the reason. A failed query is never an
empty page and no raw ``sqlite3.Error`` escapes this module.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal

from . import ERROR_STATES, envelope
from .config import Config, KanbanCfg, ThresholdsCfg, literal_board_slugs
from .profile_scope import ProfileGate
from .redact import redact_text
from .sqlite_ro import read_db

__all__ = [
    "BoardRef",
    "ChildRead",
    "COMMENT_BODY_BUDGET_BYTES",
    "COMMENT_PAGE_LIMIT",
    "CURSOR_VERSION",
    "DEFAULT_LIMIT",
    "KANBAN_SIGNAL_BOARD",
    "KANBAN_SIGNAL_BOARDS",
    "KANBAN_SIGNAL_TASK_COMMENTS",
    "KANBAN_SIGNAL_TASK_DETAIL",
    "KANBAN_SIGNAL_TASK_EVENTS",
    "KANBAN_SIGNAL_TASKS",
    "KANBAN_SIGNAL_WORKERS",
    "KanbanError",
    "MAX_LIMIT",
    "Page",
    "TaskDetail",
    "TaskPage",
    "TASK_CHILD_PAGE_LIMIT",
    "TASK_COMMENT_BODY_CHARS",
    "TASK_DETAIL_BODY_CHARS",
    "TASK_DETAIL_LINK_LIMIT",
    "TASK_PAGE_BUDGET_BYTES",
    "TASK_PAGE_LIMIT",
    "TERMINAL_RUN_STATUSES",
    "WORKER_LIVENESS_CAVEAT",
    "WorkerRead",
    "discover_boards",
    "fetch_task",
    "list_comments",
    "list_events",
    "list_task_page",
    "list_tasks",
    "read_board_snapshot",
    "read_task_comments",
    "read_task_detail",
    "read_task_events",
    "read_workers",
]

#: Signal names the tool layer (FM-32a.3) puts on the envelopes.
KANBAN_SIGNAL_BOARD: Final = "kanban.board"
KANBAN_SIGNAL_BOARDS: Final = "kanban.boards"
KANBAN_SIGNAL_TASKS: Final = "kanban.tasks"
KANBAN_SIGNAL_TASK_DETAIL: Final = "kanban.task_detail"
KANBAN_SIGNAL_TASK_COMMENTS: Final = "kanban.task_comments"
KANBAN_SIGNAL_TASK_EVENTS: Final = "kanban.task_events"
KANBAN_SIGNAL_WORKERS: Final = "kanban.workers"

#: Default page sizes for the part-3 observability tools (FM-32a.4.3). Both clamp to
#: :data:`MAX_LIMIT` (500) exactly like ``fleet_tasks``/``fleet_workers``.
TASK_CHILD_PAGE_LIMIT: Final = 100

#: ``fleet_task_comments`` body excerpt budget, post-redaction characters. Comment bodies
#: are **opt-in**: with ``include_body=false`` (the default) no body text is emitted at
#: all, only ``chars``/``has_body``.
TASK_COMMENT_BODY_CHARS: Final = 2000

#: ``fleet_task_detail`` body excerpt budget (post-redaction characters). Comment bodies
#: and event payloads stay out of this tool; only the task's own body is excerpted.
TASK_DETAIL_BODY_CHARS: Final = 2000

#: Parent/child ids ``fleet_task_detail`` returns per direction. ``task_links`` is a
#: many-to-many edge table, so either side of one task can hold arbitrarily many rows — a
#: synthetic board with 6,000 edges produced an 85,665-byte document while the detail tool's
#: byte guard only dropped the body. The list itself is capped here, and the full distinct
#: count is reported beside it so the caller sees how much was withheld.
TASK_DETAIL_LINK_LIMIT: Final = 500

#: Run statuses that end a claim in the schema where ``task_runs.ended_at`` is absent and
#: the open/dead decision can only be taken from ``status``. Unknown statuses count as
#: **open** on purpose: a claim this reader cannot classify must not be reported as gone.
TERMINAL_RUN_STATUSES: Final = frozenset(
    {"completed", "crashed", "reclaimed", "blocked", "failed", "gave_up"}
)

#: The honest limit of ``fleet_workers``. Kanban records claims; it does not probe
#: processes, and the live board's ``worker_pid``/``worker_started_at``/``claim_expires``
#: columns are empty on every row, so a claim row proves a dispatch happened — never that
#: a worker is alive now.
WORKER_LIVENESS_CAVEAT: Final = (
    "a claim row proves a run was dispatched, not that a worker process is alive: "
    "kanban records claims (task_runs.status/ended_at, last_heartbeat_at, claim_expires) "
    "and FleetWatch does not scan processes; judge liveness from last_claim_age_s/"
    "heartbeat_age_s/claim_expired, never from an invented status field"
)

# ---------------------------------------------------------------------------
# Keyset paging machinery — UNWIRED (M4 target, see DESIGN §6.7.4).
#
# The cursor constants below, _encode_cursor/_decode_cursor, class Page and the
# functions they serve (list_tasks, list_events, list_comments) have no production
# caller: the shipped MCP kanban tools page with integer ``offset`` and
# ``has_more``/``next_offset`` (list_task_page, read_task_comments, read_task_events),
# and only tests exercise this path. Do not mistake it for live paging. It is kept
# deliberately as the M4 migration candidate; any cutover must be additive (a new
# ``cursor`` field beside ``offset``, old-offset compatibility, dual-read) so existing
# client walks keep working. docs/kanban.md is the authority for current behaviour.
# ---------------------------------------------------------------------------

#: Cursor payload grammar. ``h``/``b`` bind the board, ``s`` the task scope, ``f`` the
#: filter fingerprint and ``a`` the keyset anchor. ``k`` and ``d`` make a cursor from
#: one list unusable on another even before the fingerprint check.
#: UNWIRED — M4 target (see DESIGN §6.7.4); no shipped tool accepts this cursor.
CURSOR_VERSION: Final = 1
_CURSOR_KEYS: Final = frozenset({"v", "k", "h", "b", "s", "a", "d", "f"})
_CURSOR_MAX_CHARS: Final = 4096

#: FleetWatch's own page cap (upstream has none; DESIGN §6.7.5 sets 500).
DEFAULT_LIMIT: Final = 50
MAX_LIMIT: Final = 500

#: Page/budget defaults live on :class:`~hermes_fleetwatch.core.config.KanbanCfg` and are
#: derived **here, once**, so a function called without a ``cfg`` can never drift from the
#: dataclass defaults (pinned by ``test_module_defaults_derive_from_kanban_cfg``).
_KANBAN_DEFAULTS: Final = KanbanCfg()

#: Default page size for comment listing when the caller passes no ``limit``.
COMMENT_PAGE_LIMIT: Final = _KANBAN_DEFAULTS.comment_page_limit
#: Per-call ceiling on returned (redacted, per-comment-capped) comment body characters.
COMMENT_BODY_BUDGET_BYTES: Final = _KANBAN_DEFAULTS.comment_body_budget_bytes

#: ``fleet_tasks`` page defaults (FM-32a.4.1): 100 rows unless the caller asks for fewer,
#: clamped at the DESIGN §6.7.5 hard cap of :data:`MAX_LIMIT` (500).
TASK_PAGE_LIMIT: Final = 100

#: Per-call ceiling on the serialized rows a task page may return, in bytes. Same shape as
#: the ``kanban.comment_body_budget_bytes`` budget (FM-32a.3, issue #18): rows are kept
#: newest-first until the next one would overshoot, and the caller learns how many were
#: dropped so the response size is bounded without silently losing data.
TASK_PAGE_BUDGET_BYTES: Final = 65536

#: Real rows exceed these caps (fact sheet: titles ≤ 250 chars, comment bodies ≤ 8790,
#: event payloads ≤ 1615), so truncation is exercised by live data, not hypothetical.
MAX_TITLE_CHARS: Final = 250
MAX_COMMENT_CHARS: Final = _KANBAN_DEFAULTS.max_comment_chars
MAX_EVENT_PAYLOAD_CHARS: Final = 1615

#: Observed vocabulary (fact sheet §2). ``status`` is open, so an unlisted value is
#: passed through lowercased and counted rather than treated as a schema error.
KNOWN_TASK_STATUSES: Final = frozenset(
    {
        "done",
        "archived",
        "blocked",
        "ready",
        "review",
        "running",
        "triage",
        "todo",
        "scheduled",
    }
)

#: Scalar task columns emitted by list rows. ``title``/``body`` are deliberately absent:
#: a list row carries presence/length metadata only, and body text requires
#: :func:`fetch_task` with an explicit ``max_chars``.
_TASK_LIST_COLUMNS: Final = (
    "id",
    "status",
    "assignee",
    "priority",
    "created_by",
    "created_at",
    "started_at",
    "completed_at",
    "scheduled_until",
    "workspace_kind",
    "branch_name",
    "project_id",
    "claim_expires",
    "worker_pid",
    "consecutive_failures",
    "max_runtime_seconds",
    "last_heartbeat_at",
    "current_run_id",
    "block_kind",
    "block_recurrences",
    "tenant",
    "session_id",
    "idempotency_key",
    "workflow_template_id",
    "current_step_key",
    "model_override",
    "provider_override",
    "reasoning_effort",
    "max_retries",
    "goal_mode",
    "goal_max_turns",
)

#: Required columns for the feature-detected tables (DESIGN §6.7.2). Everything else
#: in the live schema is optional so a schema extension never breaks the reader.
_REQUIRED_SCHEMA: Final = {
    "tasks": ("id", "status", "created_at"),
    "task_events": ("id", "task_id", "kind", "created_at"),
    "task_comments": ("id", "task_id", "body", "created_at"),
}

_READ_TMP_PREFIX: Final = "hermes-fleetwatch-kanban"


class KanbanError(Exception):
    """A failed kanban read, carrying the envelope state/code the tool layer needs."""

    def __init__(self, code: str, reason: str, *, state: str | None = None) -> None:
        if code not in ERROR_STATES:
            raise ValueError(f"unknown error code {code!r}")
        self.code = code
        self.state = state if state is not None else ERROR_STATES[code][0]
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class BoardRef:
    """One allowlisted board in one home.

    ``path`` is the board directory; the database is ``path/kanban.db`` except for
    the legacy ``default`` board, whose database is ``<home>/kanban.db``.
    ``db_present`` is a stat result only — it never proves the file is readable.
    """

    home: str
    slug: str
    path: Path
    db_present: bool

    @property
    def db_path(self) -> Path:
        if self.slug == "default":
            return Path(self.home) / "kanban.db"
        return self.path / "kanban.db"


#: UNWIRED — M4 target (see DESIGN §6.7.4). Only tests construct or consume this type;
#: the shipped MCP tools return offset pages (TaskPage, comment/event documents) and
#: never emit ``next_cursor`` or ``revision`` from here. Kept as the migration candidate.
@dataclass(frozen=True)
class Page:
    """One keyset page plus the watermark observed while reading it.

    Unpacks as the four-value contract ``rows, next_cursor, has_more,
    truncated_reason``; ``revision``, ``tier`` and ``read_at`` are echoed metadata.
    """

    rows: list[dict[str, Any]]
    next_cursor: str | None
    has_more: bool
    truncated_reason: str | None
    #: Machine token for a *budget* stop, not a per-field clip. Set to
    #: ``E_KANBAN_LIMIT_TRUNCATED`` (registered in ``core.__init__`` with state ``ok``;
    #: DESIGN §6.7.5) when the per-call byte budget ended the page; the tool layer
    #: (FM-32a.4) maps it onto the envelope ``code``. Never invents a new code.
    limit_code: str | None = None
    revision: dict[str, Any] = field(default_factory=dict)
    tier: str = ""
    read_at: int = 0

    def __iter__(self) -> Iterator[Any]:
        yield self.rows
        yield self.next_cursor
        yield self.has_more
        yield self.truncated_reason


@dataclass(frozen=True, slots=True)
class TaskPage:
    """One offset-addressed page of ``fleet_tasks`` rows (FM-32a.4.1).

    Offset paging (not keyset) is the published contract for this tool, so ``next_offset``
    is the only continuation token: there is no cursor to leak a fingerprint or a board
    identity into. ``dropped`` counts rows removed by the per-call byte budget so a caller
    can tell a budget stop from the end of the board; the read itself still succeeded.
    """

    rows: list[dict[str, Any]]
    offset: int
    limit: int
    has_more: bool
    next_offset: int | None
    dropped: int
    revision: dict[str, Any]
    tier: str
    read_at: int


@dataclass(frozen=True, slots=True)
class TaskDetail:
    """One task's detail row (``fleet_task_detail``, FM-32a.4.2).

    ``row`` carries the task fields plus a *redacted* body excerpt
    (``TASK_DETAIL_BODY_CHARS`` max, ``body_truncated`` when clipped). ``parents`` and
    ``children`` are ids from ``task_links`` (the live schema has no ``parent_id``
    column — the relation is many-to-many, so a task can have several parents), capped at
    :data:`TASK_DETAIL_LINK_LIMIT` per direction; ``parents_total``/``children_total``
    carry the full distinct counts so the caller can see what the cap withheld.
    ``links_available`` is false when the board has no ``task_links`` table, and
    ``comment_count``/``event_count`` are ``None`` (not ``0``) when the board has no
    such table: a count that could not be taken is never reported as a zero.
    Comment bodies and event payloads are deliberately **not** read here.
    """

    row: dict[str, Any]
    parents: list[str]
    children: list[str]
    links_available: bool
    parents_total: int
    children_total: int
    comment_count: int | None
    event_count: int | None
    revision: dict[str, Any]
    tier: str
    read_at: int


@dataclass(frozen=True, slots=True)
class ChildRead:
    """One offset-addressed, newest-first page of a task's comments or events (FM-32a.4.3).

    ``rows`` are already shaped for the wire (comments: metadata only unless
    ``include_body``; events: allowlisted payload scalars only — never the raw payload
    text). ``total`` is the exact count of rows matching the same ``since`` filter.

    The page publishes the same continuation contract as :class:`TaskPage`:
    ``has_more``/``next_offset`` address the rest of the history with plain integers, so a
    caller always reaches every row no matter how small the byte budget made the page.
    ``next_offset`` is ``None`` on the terminal page. The tool layer may still trim rows
    with the 65,536-byte guard; it advances ``next_offset`` past the rows it delivered,
    never past the rows it withheld.
    """

    rows: list[dict[str, Any]]
    total: int
    offset: int
    limit: int
    has_more: bool
    next_offset: int | None
    tier: str
    revision: dict[str, Any]
    read_at: int


@dataclass(frozen=True, slots=True)
class WorkerRead:
    """One board's open worker claims (``fleet_workers``, FM-32a.4.2).

    Every row is a ``task_runs`` row that the board still considers open — decided from
    ``ended_at IS NULL`` when that column exists, else from ``status`` not being in
    :data:`TERMINAL_RUN_STATUSES`. ``basis`` names the rule that was actually used so the
    caller can tell a real "no open claim" from "this board has no claim ledger at all".
    ``profile_filter`` echoes the profile the rows were actually filtered by — ``None``
    when no filter was asked for *and* when the board's ``task_runs`` has no ``profile``
    column, because a filter that could not be applied must never be reported as applied.
    A filter naming a profile outside ``sessions.allow_profiles`` is also echoed as
    ``None``: ``profile_denied`` suppresses both the clause and its echo so a hidden name
    and a name that never existed return the same page.
    Ages are computed against ``read_at``; nothing here claims a process is alive
    (see :data:`WORKER_LIVENESS_CAVEAT`).
    """

    rows: list[dict[str, Any]]
    runs_total: int
    runs_by_status: dict[str, int]
    last_claim_at: int | None
    basis: str
    profile_filter: str | None
    heartbeat_stale_s: int
    claim_stale_s: int
    tier: str
    read_at: int
    truncated: bool
    dropped: int


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------


def discover_boards(cfg: Config) -> list[BoardRef]:
    """Resolve the explicit ``boards.include`` allowlist to board references.

    An empty allowlist yields **zero** boards: this API never falls back to "all".
    Unknown directories are ignored. A slug that exists in no included home still
    yields one reference with ``db_present=False`` so the caller can answer
    ``E_NOT_FOUND`` for that board instead of silently dropping it. Blue-green style
    duplicates across homes produce one reference per home that actually has the
    directory; ``fleet_tasks`` refuses to guess when a slug resolves more than once
    (``E_KANBAN_SCOPE_AMBIGUOUS``) while ``fleet_boards`` lists the slug once, under the
    first home that resolved it, flagged ``duplicate_homes``.

    Entries must be literal slugs: fnmatch patterns, absolute paths and ``..`` raise
    :class:`hermes_fleetwatch.core.config.ConfigError` (the snapshot keeps fnmatch
    semantics; this API cannot resolve a glob to one database).
    """
    slugs = literal_board_slugs(cfg.boards.include)
    if not slugs:
        return []
    # ``exclude`` wins over an include match (docs/config.md): a board the operator
    # subtracted is not readable through the tool API either, and it is subtracted before
    # any directory is resolved so an excluded board is not even stat()ed.
    excluded = set(literal_board_slugs(cfg.boards.exclude, path="$.boards.exclude"))
    slugs = tuple(slug for slug in slugs if slug not in excluded)
    if not slugs:
        return []

    homes = [Path(home) for home in cfg.homes]
    refs: list[BoardRef] = []
    resolved: set[str] = set()
    for home in homes:
        for slug in slugs:
            path = home / "kanban" / "boards" / slug
            if slug == "default":
                db_present = (home / "kanban.db").is_file()
                if db_present or path.is_dir():
                    refs.append(BoardRef(str(home), slug, path, db_present))
                    resolved.add(slug)
            elif path.is_dir():
                refs.append(BoardRef(str(home), slug, path, (path / "kanban.db").is_file()))
                resolved.add(slug)

    # Allowlisted but absent everywhere: report it once, never crash, never invent a
    # different board in its place.
    fallback_home = str(homes[0]) if homes else ""
    for slug in slugs:
        if slug not in resolved:
            refs.append(
                BoardRef(
                    fallback_home,
                    slug,
                    Path(fallback_home) / "kanban" / "boards" / slug,
                    False,
                )
            )
    return refs


# ---------------------------------------------------------------------------
# snapshot
# ---------------------------------------------------------------------------


def read_board_snapshot(
    board: BoardRef,
    cfg: Config,
    *,
    tmp_root: str | Path | None = None,
    read_at: int | None = None,
    prefer: Literal["ro", "copy"] = "ro",
) -> dict[str, Any]:
    """Return an envelope-shaped summary of one board.

    Never raises for a read fault, open or query time: a missing database is
    ``unreachable`` / ``E_NOT_FOUND``; an unreadable one, or a lock/I-O failure on a
    handle that opened, is ``unreachable`` / ``E_LOCK_ABSENT_RO_FAIL`` (reason quotes
    the SQLite error); any other query-time failure (e.g. a malformed page) is
    ``unknown`` / ``E_PARSE``; and a schema without the required tables/columns is
    ``unknown`` / ``E_SCHEMA_MISMATCH``. A successful read of an empty board is
    ``empty`` with ``code=None`` — absence proven by a successful read, never by a
    failed open or a failed query.
    """
    signal = KANBAN_SIGNAL_BOARD
    source = str(board.db_path)
    if not board.db_present:
        return envelope(
            signal,
            None,
            state="unreachable",
            source=source,
            reason=f"board {board.slug!r} has no kanban.db under {board.home}",
            code="E_NOT_FOUND",
            read_at=read_at,
        )

    try:
        with _query_open(
            board, cfg, tmp_root=tmp_root, action="board snapshot", prefer=prefer
        ) as read:
            missing = _missing_schema(read.conn)
            if missing:
                return envelope(
                    signal,
                    None,
                    state="unknown",
                    source=source,
                    reason="board schema is missing " + ", ".join(missing),
                    code="E_SCHEMA_MISMATCH",
                    read_at=read_at,
                )
            revision = _revision(read.conn)
            counts = _counts(read.conn)
            by_status = _counts_by_status(read.conn)
            last_activity = _last_activity(read.conn)
            tiers = {
                "tasks": bool(_columns(read.conn, "tasks")),
                "task_events": bool(_columns(read.conn, "task_events")),
                "task_comments": bool(_columns(read.conn, "task_comments")),
                "task_runs": bool(_columns(read.conn, "task_runs")),
            }
    except KanbanError as exc:
        return envelope(
            signal,
            None,
            state=exc.state,
            source=source,
            reason=exc.reason,
            code=exc.code,
            read_at=read_at,
        )

    value = {
        "home": board.home,
        "slug": board.slug,
        "path": str(board.db_path),
        "tier": read.tier,
        # A mode=ro open may have created this sidecar; disclosure is not a warning.
        "shm_may_have_been_created": read.tier == "ro",
        "tables": tiers,
        "counts": counts,
        "counts_by_status": by_status,
        # Newest timestamp the board itself records (tasks, events, comments), never a
        # file mtime: a writer that touches the DB without committing is not activity.
        "last_activity_at": last_activity,
        "unknown_statuses": sorted(set(by_status) - KNOWN_TASK_STATUSES),
        "revision": revision,
    }
    total = counts.get("tasks", 0)
    if total == 0:
        return envelope(
            signal,
            value,
            state="empty",
            source=source,
            reason="board opened successfully and holds no tasks",
            read_at=read_at,
        )
    return envelope(signal, value, state="ok", source=source, read_at=read_at)


# ---------------------------------------------------------------------------
# task listing / body fetch
# ---------------------------------------------------------------------------


#: UNWIRED — M4 target (see DESIGN §6.7.4). Keyset paging over the tasks table; no
#: production caller. The shipped ``fleet_tasks`` tool pages by offset (list_task_page).
def list_tasks(
    board: BoardRef,
    *,
    status: str | None = None,
    assignee: str | None = None,
    tenant: str | None = None,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    cfg: Config | None = None,
    tmp_root: str | Path | None = None,
    read_at: int | None = None,
) -> Page:
    """Return one page of bodyless task rows, newest first.

    Ordering is ``(created_at DESC, id DESC)`` — ``created_at`` ties are real in the
    live board, so ``id`` is the tiebreaker and ``rowid`` is never used.

    ``status`` is compared case-insensitively after trimming and recorded lowercase;
    unknown values are legal (the column is an open vocabulary). ``assignee`` is an
    exact match. ``tenant`` is accepted for forward compatibility but carries no
    meaning today: the fact sheet measured ``tasks.tenant`` as NULL on 100% of rows,
    so a tenant filter normally returns an empty page — it never widens scope.

    The list projection excludes ``title``/``body`` (and other free text); rows carry
    ``has_title``/``title_chars``/``has_body``/``body_chars`` instead. Use
    :func:`fetch_task` to read text with an explicit ``max_chars`` cap.
    """
    page_size = _validate_limit(limit)
    filters = {
        "kind": "tasks",
        "home": board.home,
        "board": board.slug,
        "status": _normalize_status(status),
        "assignee": assignee,
        "tenant": tenant,
    }
    fingerprint = _fingerprint(filters)

    with _query_open(board, cfg, tmp_root=tmp_root, action="list tasks") as read:
        columns = _require_schema(read.conn, "tasks", _REQUIRED_SCHEMA["tasks"])
        available = set(columns)
        select_parts: list[str] = []
        for name in _TASK_LIST_COLUMNS:
            select_parts.append(name if name in available else f"NULL AS {name}")
        select_parts.append(
            "length(title) AS _title_chars" if "title" in available else "NULL AS _title_chars"
        )
        select_parts.append(
            "length(body) AS _body_chars" if "body" in available else "NULL AS _body_chars"
        )
        select_parts.append(
            "length(result) AS _result_chars" if "result" in available else "NULL AS _result_chars"
        )

        clauses: list[str] = []
        params: list[Any] = []
        if filters["status"] is not None:
            clauses.append("lower(trim(status)) = ?")
            params.append(filters["status"])
        if assignee is not None:
            clauses.append("assignee = ?")
            params.append(assignee)
        if tenant is not None:
            clauses.append("tenant = ?" if "tenant" in available else "0 = 1")
            params.append(tenant)
        anchor = _decode_cursor(
            cursor,
            filters=filters,
            fingerprint=fingerprint,
            kind="tasks",
            board=board,
            task_id=None,
        )
        if anchor is not None:
            anchor_ts, anchor_id = _task_anchor(anchor)
            _assert_task_anchor(read.conn, anchor_ts, anchor_id)
            clauses.append("(created_at < ? OR (created_at = ? AND id < ?))")
            params.extend([anchor_ts, anchor_ts, anchor_id])

        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT {', '.join(select_parts)} FROM tasks{where} "
            "ORDER BY created_at DESC, id DESC LIMIT ?"
        )
        params.append(page_size + 1)
        cursor_obj = read.conn.execute(sql, params)
        names = [description[0] for description in cursor_obj.description or ()]
        raws = cursor_obj.fetchall()
        has_more = len(raws) > page_size
        delivered = raws[:page_size]
        rows = [_task_row(dict(zip(names, raw, strict=False))) for raw in delivered]

        next_cursor = None
        if has_more and rows:
            next_cursor = _encode_cursor(
                kind="tasks",
                board=board,
                task_id=None,
                anchor=[
                    _int_or_zero(rows[-1].get("created_at")),
                    str(rows[-1].get("id")),
                ],
                order="desc",
                fingerprint=fingerprint,
            )
        revision = _revision(read.conn)
        tier = read.tier
        stamp = _now(read_at)

    clipped = sorted({field for row in rows for field in row.get("_clipped", ())})
    for row in rows:
        row.pop("_clipped", None)
    return Page(
        rows=rows,
        next_cursor=next_cursor,
        has_more=has_more,
        truncated_reason=",".join(clipped) if clipped else None,
        revision=revision,
        tier=tier,
        read_at=stamp,
    )


#: ``fleet_tasks`` row shape (FM-32a.4.1). Titles are included here — the tool exists to
#: show them — but only redacted and capped exactly like :func:`fetch_task` does.
_TASK_PAGE_COLUMNS: Final = (
    "id",
    "status",
    "assignee",
    "priority",
    "created_by",
    "created_at",
    "started_at",
    "completed_at",
    "scheduled_until",
    "last_heartbeat_at",
)


def list_task_page(
    board: BoardRef,
    *,
    status: str | None = None,
    assignee: str | None = None,
    assignee_denied: bool = False,
    limit: int = TASK_PAGE_LIMIT,
    offset: int = 0,
    cfg: Config | None = None,
    tmp_root: str | Path | None = None,
    read_at: int | None = None,
    budget_bytes: int = TASK_PAGE_BUDGET_BYTES,
    prefer: Literal["ro", "copy"] = "ro",
) -> TaskPage:
    """One offset-addressed page of tasks, newest first, with redacted titles.

    This is the read behind the ``fleet_tasks`` tool. It is deliberately *not* a second
    :func:`list_tasks` mode: that function pages by opaque keyset cursor because callers
    may be resuming a scan, while the tool publishes ``offset``/``has_more``/``next_offset``
    and must stay reproducible for a caller that only ever sees integers.

    ``limit`` is validated against the same 1..:data:`MAX_LIMIT` range as every other
    kanban read (so the 500-row ceiling of :func:`read_board_snapshot` is not quietly
    exceeded); clamping happens in the tool layer, which reports it as a payload flag
    rather than an error. Rows are serialized as compact JSON and accumulated until
    ``budget_bytes`` would be exceeded, so one call can never return an unbounded body;
    the number dropped is reported instead of silently shortening the page.
    """
    page_size = _validate_limit(limit)
    if not isinstance(offset, int) or isinstance(offset, bool):
        raise ValueError("offset must be an integer")
    if offset < 0:
        raise ValueError("offset must be >= 0")
    if budget_bytes < 1:
        raise ValueError("budget_bytes must be positive")
    normalized_status = _normalize_status(status)
    if status is not None and normalized_status is None:
        raise ValueError("status must be a non-empty string")
    assignee_filter = None if assignee is None else str(assignee)
    if assignee_filter is not None and assignee_filter.strip() == "":
        raise ValueError("assignee must be a non-empty string")

    with _query_open(board, cfg, tmp_root=tmp_root, action="list tasks", prefer=prefer) as read:
        available = _columns(read.conn, "tasks")
        _require_schema(read.conn, "tasks", ("id", "status", "created_at"))
        select_parts = [
            name if name in available else f"NULL AS {name}" for name in _TASK_PAGE_COLUMNS
        ]
        select_parts.append("title" if "title" in available else "NULL AS title")

        clauses: list[str] = []
        params: list[Any] = []
        if normalized_status is not None:
            clauses.append("lower(trim(status)) = ?")
            params.append(normalized_status)
        if assignee_filter is not None and assignee_denied:
            # QA-001: a filter naming a profile outside ``sessions.allow_profiles`` is
            # answered exactly like one that matches nothing — the name never reaches the
            # SQL and the page keeps the caller's own literal in its filter echo.
            clauses.append("1 = 0")
        elif assignee_filter is not None:
            clauses.append("assignee = ?")
            params.append(assignee_filter)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT {', '.join(select_parts)} FROM tasks{where} "
            "ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
        )
        params.extend([page_size + 1, offset])
        cursor_obj = read.conn.execute(sql, params)
        names = [description[0] for description in cursor_obj.description or ()]
        raws = cursor_obj.fetchall()
        has_more = len(raws) > page_size
        delivered = raws[:page_size]
        rows = [_task_page_row(dict(zip(names, raw, strict=False))) for raw in delivered]
        revision = _revision(read.conn)
        tier = read.tier

    kept: list[dict[str, Any]] = []
    used = 0
    for row in rows:
        size = len(json.dumps(row, separators=(",", ":"), default=str).encode("utf-8"))
        if kept and used + size > budget_bytes:
            break
        kept.append(row)
        used += size
    dropped = len(rows) - len(kept)
    more = has_more or dropped > 0
    return TaskPage(
        rows=kept,
        offset=offset,
        limit=page_size,
        has_more=more,
        next_offset=(offset + len(kept)) if more else None,
        dropped=dropped,
        revision=revision,
        tier=tier,
        read_at=_now(read_at),
    )


def _task_page_row(raw: dict[str, Any]) -> dict[str, Any]:
    row: dict[str, Any] = {name: raw.get(name) for name in _TASK_PAGE_COLUMNS}
    row["status"] = _normalize_status(raw.get("status"))
    row["status_known"] = row["status"] in KNOWN_TASK_STATUSES
    title = raw.get("title")
    text = "" if title is None else redact_text(str(title))
    title_chars = len(text)
    truncated = title_chars > MAX_TITLE_CHARS
    row["title"] = text[:MAX_TITLE_CHARS]
    row["title_chars"] = title_chars
    row["title_truncated"] = truncated
    # ``updated_at`` is derived from the columns Hermes writers stamp; the tasks table has
    # no dedicated updated_at, and inventing one would make "last touched" a lie.
    stamps = [
        _int_or_zero(raw.get(name))
        for name in ("started_at", "completed_at", "last_heartbeat_at", "created_at")
    ]
    row["updated_at"] = max(stamps) if any(stamps) else raw.get("created_at")
    return row


def fetch_task(
    board: BoardRef,
    task_id: str,
    *,
    max_chars: int | None = None,
    cfg: Config | None = None,
    tmp_root: str | Path | None = None,
) -> dict[str, Any] | None:
    """Explicitly read one task including its (redacted, capped) title and body.

    Returns ``None`` when the task does not exist; that is a successful zero-row read
    and the tool layer maps it to ``empty``, never to ``unreachable``. Text is
    redacted first, then clipped; ``title_truncated``/``body_truncated`` are true only
    when clipping happened. Lengths are the original character counts. ``max_chars``
    defaults to the configured ``kanban.max_comment_chars`` (4000).
    """
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("task_id must be a non-empty string")
    cap = _positive_int(
        _kanban_settings(cfg).max_comment_chars if max_chars is None else max_chars,
        "max_chars",
    )
    with _query_open(board, cfg, tmp_root=tmp_root, action="fetch task") as read:
        columns = _require_schema(read.conn, "tasks", _REQUIRED_SCHEMA["tasks"])
        available = set(columns)
        base = [name if name in available else f"NULL AS {name}" for name in _TASK_LIST_COLUMNS]
        for name in ("title", "body", "result"):
            if name in available:
                base.append(f"length({name}) AS _{name}_chars")
        text_cols = []
        for name in ("title", "body", "result", "last_failure_error"):
            if name in available:
                text_cols.append(name)
        sql = f"SELECT {', '.join(base + text_cols)} FROM tasks WHERE id = ? LIMIT 1"
        cursor_obj = read.conn.execute(sql, (task_id,))
        names = [description[0] for description in cursor_obj.description or ()]
        raw = cursor_obj.fetchone()
        if raw is None:
            return None
        raw_row = dict(zip(names, raw, strict=False))
        row = _task_row(raw_row)
        for name in text_cols:
            value = raw_row.get(name)
            if value is None:
                continue
            text = redact_text(str(value))
            original = len(text)
            clipped = text
            truncated = False
            limit = MAX_TITLE_CHARS if name == "title" else cap
            if len(text) > limit:
                clipped = text[:limit]
                truncated = True
            row[name] = clipped
            row[f"{name}_chars"] = original
            row[f"{name}_truncated"] = truncated
        return row


# ---------------------------------------------------------------------------
# events / comments
# ---------------------------------------------------------------------------


#: UNWIRED — M4 target (see DESIGN §6.7.4). Keyset paging over task_events; no production
#: caller. The shipped ``fleet_task_events`` tool pages by offset (read_task_events).
def list_events(
    task: str,
    *,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    board: BoardRef | None = None,
    cfg: Config | None = None,
    tmp_root: str | Path | None = None,
) -> Page:
    """Return one page of a task's events, newest first (keyset by ``id DESC``).

    ``payload`` is JSON-decoded when possible. A malformed payload is kept as the raw
    string with ``payload_json=False``; it never fails the page. Payload text is
    redacted, then clipped to the measured 1615-character maximum with
    ``payload_truncated`` and the post-redaction original ``payload_chars``.
    """
    if board is None:
        raise ValueError("board is required")
    return _list_child_rows(
        board,
        task=task,
        table="task_events",
        kind="events",
        page_size=_validate_limit(limit),
        cursor=cursor,
        cfg=cfg,
        tmp_root=tmp_root,
        include_body=False,
        body_budget=None,
        max_comment_chars=_kanban_settings(cfg).max_comment_chars,
    )


#: UNWIRED — M4 target (see DESIGN §6.7.4). Keyset paging over task_comments; no production
#: caller. The shipped ``fleet_task_comments`` tool pages by offset (read_task_comments).
def list_comments(
    task: str,
    *,
    limit: int | None = None,
    include_body: bool | None = None,
    cursor: str | None = None,
    board: BoardRef | None = None,
    cfg: Config | None = None,
    tmp_root: str | Path | None = None,
) -> Page:
    """Return one page of a task's comments, newest first (keyset by ``id DESC``).

    Bodies are **opt-in**. With ``include_body`` unset/false (the default, and the
    ``kanban.include_comment_body`` config value when unset) each row carries ``id``,
    ``task_id``, ``author``, ``created_at``, ``body_chars`` (post-redaction length) and
    ``has_body`` — and no ``body`` key at all.

    With ``include_body=True`` each ``body`` is redacted, capped at
    ``kanban.max_comment_chars`` (4000), and flagged with ``body_truncated``. The page
    also stops once the returned body text would exceed
    ``kanban.comment_body_budget_bytes`` (32768) characters: the offending row and every
    later row are omitted (bodies are never partial), ``has_more`` stays true,
    ``next_cursor`` anchors the last **delivered** row, ``truncated_reason`` gains the
    ``body_bytes`` token and ``Page.limit_code`` is ``E_KANBAN_LIMIT_TRUNCATED``. A single
    body larger than the whole budget is delivered whole so pagination always advances.

    ``limit`` is the page size; when omitted it is ``kanban.comment_page_limit`` (20,
    clamped to the hard :data:`MAX_LIMIT`). An explicit ``limit`` is honoured.
    """
    if board is None:
        raise ValueError("board is required")
    settings = _kanban_settings(cfg)
    if include_body is None:
        include_body = settings.include_comment_body
    if not isinstance(include_body, bool):
        raise ValueError("include_body must be a boolean")
    page_size = (
        _validate_limit(min(settings.comment_page_limit, MAX_LIMIT))
        if limit is None
        else _validate_limit(limit)
    )
    return _list_child_rows(
        board,
        task=task,
        table="task_comments",
        kind="comments",
        page_size=page_size,
        cursor=cursor,
        cfg=cfg,
        tmp_root=tmp_root,
        include_body=include_body,
        body_budget=settings.comment_body_budget_bytes,
        max_comment_chars=settings.max_comment_chars,
    )


def _list_child_rows(
    board: BoardRef,
    *,
    task: str,
    table: Literal["task_events", "task_comments"],
    kind: Literal["events", "comments"],
    page_size: int,
    cursor: str | None,
    cfg: Config | None,
    tmp_root: str | Path | None,
    include_body: bool,
    body_budget: int | None,
    max_comment_chars: int,
) -> Page:
    if not isinstance(task, str) or not task:
        raise ValueError("task must be a non-empty task id")
    budget_hit = False
    filters = {
        "kind": kind,
        "home": board.home,
        "board": board.slug,
        "task": task,
    }
    fingerprint = _fingerprint(filters)
    with _query_open(board, cfg, tmp_root=tmp_root, action=f"list {kind}") as read:
        columns = _require_schema(read.conn, table, _REQUIRED_SCHEMA[table])
        available = set(columns)
        anchor = _decode_cursor(
            cursor,
            filters=filters,
            fingerprint=fingerprint,
            kind=kind,
            board=board,
            task_id=task,
        )
        clauses = ["task_id = ?"]
        params: list[Any] = [task]
        if anchor is not None:
            anchor_id = _child_anchor(anchor)
            _assert_child_anchor(read.conn, table, anchor_id, task)
            clauses.append("id < ?")
            params.append(anchor_id)
        select_parts = ["id", "task_id", "created_at"]
        select_parts.append("kind" if "kind" in available else "NULL AS kind")
        select_parts.append("run_id" if "run_id" in available else "NULL AS run_id")
        select_parts.append("author" if "author" in available else "NULL AS author")
        select_parts.append("body" if "body" in available else "NULL AS body")
        select_parts.append("payload" if "payload" in available else "NULL AS payload")
        sql = (
            f"SELECT {', '.join(select_parts)} FROM {table} "
            f"WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?"
        )
        params.append(page_size + 1)
        cursor_obj = read.conn.execute(sql, params)
        names = [description[0] for description in cursor_obj.description or ()]
        raws = cursor_obj.fetchall()
        has_more = len(raws) > page_size
        delivered = raws[:page_size]
        rows = (
            [_event_row(dict(zip(names, raw, strict=False))) for raw in delivered]
            if kind == "events"
            else [
                _comment_row(
                    dict(zip(names, raw, strict=False)),
                    include_body=include_body,
                    max_chars=max_comment_chars,
                )
                for raw in delivered
            ]
        )
        if kind == "comments" and include_body and body_budget is not None:
            # Byte budget: spend on post-redaction, post-cap body characters. Always keep
            # the first row — a body bigger than the whole budget is delivered whole (never
            # partial) so the cursor can advance; every later row that would overshoot is
            # omitted, not clipped.
            kept: list[dict[str, Any]] = []
            spent = 0
            for row in rows:
                cost = len(row.get("body") or "")
                if kept and spent + cost > body_budget:
                    budget_hit = True
                    break
                kept.append(row)
                spent += cost
            rows = kept
            if budget_hit:
                has_more = True
        next_cursor = None
        if has_more and rows:
            next_cursor = _encode_cursor(
                kind=kind,
                board=board,
                task_id=task,
                anchor=[_int_or_zero(rows[-1].get("id"))],
                order="desc",
                fingerprint=fingerprint,
            )
        revision = _revision(read.conn)
        tier = read.tier
        stamp = _now(None)

    clipped = sorted({field for row in rows for field in row.get("_clipped", ())})
    if budget_hit:
        clipped = sorted({*clipped, "body_bytes"})
    for row in rows:
        row.pop("_clipped", None)
    return Page(
        rows=rows,
        next_cursor=next_cursor,
        has_more=has_more,
        truncated_reason=",".join(clipped) if clipped else None,
        limit_code="E_KANBAN_LIMIT_TRUNCATED" if budget_hit else None,
        revision=revision,
        tier=tier,
        read_at=stamp,
    )


# ---------------------------------------------------------------------------
# row shaping
# ---------------------------------------------------------------------------


def _task_row(raw: dict[str, Any]) -> dict[str, Any]:
    row = {name: raw.get(name) for name in _TASK_LIST_COLUMNS}
    row["status"] = _normalize_status(raw.get("status"))
    row["status_known"] = row["status"] in KNOWN_TASK_STATUSES
    title_chars = _int_or_zero(raw.get("_title_chars"))
    body_chars = _int_or_zero(raw.get("_body_chars"))
    result_chars = _int_or_zero(raw.get("_result_chars"))
    row["has_title"] = title_chars > 0
    row["has_body"] = body_chars > 0
    row["has_result"] = result_chars > 0
    row["title_chars"] = title_chars
    row["body_chars"] = body_chars
    row["result_chars"] = result_chars
    return row


def _event_row(raw: dict[str, Any]) -> dict[str, Any]:
    payload = raw.get("payload")
    clipped: list[str] = []
    parsed: Any = None
    is_json = False
    original = 0
    if payload is None:
        payload_text: str | None = None
    else:
        payload_text = redact_text(str(payload))
        original = len(payload_text)
        if len(payload_text) > MAX_EVENT_PAYLOAD_CHARS:
            payload_text = payload_text[:MAX_EVENT_PAYLOAD_CHARS]
            clipped.append("payload")
        try:
            parsed = json.loads(payload_text)
            is_json = True
        except (ValueError, TypeError):
            parsed = payload_text
    return {
        "id": raw.get("id"),
        "task_id": raw.get("task_id"),
        "kind": raw.get("kind"),
        "run_id": raw.get("run_id"),
        "created_at": raw.get("created_at"),
        "payload_present": payload is not None,
        "payload_json": is_json,
        "payload": parsed,
        "payload_chars": original,
        "payload_truncated": "payload" in clipped,
        "_clipped": clipped,
    }


def _comment_row(raw: dict[str, Any], *, include_body: bool, max_chars: int) -> dict[str, Any]:
    clipped: list[str] = []
    body = raw.get("body")
    original = 0
    text: str | None = None
    if body is not None:
        text = redact_text(str(body))
        original = len(text)
        if include_body and len(text) > max_chars:
            text = text[:max_chars]
            clipped.append("body")
    row: dict[str, Any] = {
        "id": raw.get("id"),
        "task_id": raw.get("task_id"),
        "author": raw.get("author"),
        "created_at": raw.get("created_at"),
        "body_chars": original,
        "has_body": bool(text),
    }
    if include_body:
        row["body"] = text
        row["body_truncated"] = "body" in clipped
    row["_clipped"] = clipped
    return row


# ---------------------------------------------------------------------------
# tool-grade comments / events reads (FM-32a.4.3)
# ---------------------------------------------------------------------------

#: Payload keys ``fleet_task_events`` may echo. They are identity/status/count fields
#: observed on the live board (FM-32a.4.3 schema probe); nothing here can embed prose.
#: ``actor`` is included because the row's actor *hint* is derived from it first: a key the
#: docs promise is honoured but that the allowlist dropped would make the hint unreachable.
_EVENT_PAYLOAD_SCALARS: Final = frozenset(
    {
        "actor",
        "assigned_at",
        "assignee",
        "author",
        "branch_name",
        "by",
        "claimer",
        "child",
        "child_id",
        "creator_task_id",
        "demoted",
        "effective_limit",
        "exit_code",
        "expires",
        "failures",
        "from",
        "from_decompose_of",
        "goal_mode",
        "implementer",
        "kind",
        "len",
        "manual",
        "model_override",
        "parent",
        "parent_id",
        "pid",
        "prev_pid",
        "profile",
        "project_id",
        "provider_override",
        "recurrences",
        "reviewer",
        "run_id",
        "shard",
        "source_status",
        "started_at",
        "status",
        "sticky",
        "tenant",
        "termination_attempted",
        "to",
        "trigger_outcome",
        "workspace_kind",
    }
)

#: Payload keys that are short free text: emitted only after redaction and a hard cap,
#: with ``payload_truncated`` telling the caller a value was clipped.
_EVENT_PAYLOAD_TEXT: Final = frozenset({"error", "reason", "summary"})

_EVENT_PAYLOAD_VALUE_CHARS: Final = 120
_EVENT_PAYLOAD_TEXT_CHARS: Final = 160


def _validate_since(since: int | None) -> int | None:
    """Validate the ``since`` bound: an inclusive, non-negative unix timestamp."""
    if since is None:
        return None
    if isinstance(since, bool) or not isinstance(since, int):
        raise ValueError("since must be an integer unix timestamp (seconds)")
    if since < 0:
        raise ValueError("since must be a non-negative unix timestamp (seconds)")
    return since


def _task_exists(conn: sqlite3.Connection, task_id: str) -> bool:
    """Whether the board holds the task; the schema is required, not assumed."""
    _require_schema(conn, "tasks", _REQUIRED_SCHEMA["tasks"])
    found = conn.execute("SELECT 1 FROM tasks WHERE id = ? LIMIT 1", (task_id,)).fetchone()
    return found is not None


def _validate_offset(offset: int) -> int:
    """Validate the ``offset`` cursor: a plain, non-negative integer.

    Offset paging is the published contract for the kanban tools (see :func:`list_task_page`):
    a repeated call with the same arguments returns the same page, and ``next_offset`` is
    the only continuation state a client has to carry.
    """
    if isinstance(offset, bool) or not isinstance(offset, int):
        raise ValueError("offset must be an integer")
    if offset < 0:
        raise ValueError("offset must be >= 0")
    return offset


def read_task_comments(
    board: BoardRef,
    task_id: str,
    *,
    since: int | None = None,
    limit: int = TASK_CHILD_PAGE_LIMIT,
    offset: int = 0,
    include_body: bool = False,
    body_max_chars: int = TASK_COMMENT_BODY_CHARS,
    cfg: Config | None = None,
    tmp_root: str | Path | None = None,
    read_at: int | None = None,
    prefer: Literal["ro", "copy"] = "ro",
) -> ChildRead | None:
    """One task's comments, newest first, metadata-only unless ``include_body``.

    Bodies are **opt-in**: with ``include_body=False`` each row carries
    ``id``/``author``/``created_at``/``chars``/``has_body`` and no body text — ``chars`` is
    still the post-redaction length, computed in memory and never emitted. With
    ``include_body=True`` a redacted excerpt capped at ``body_max_chars`` is added with
    ``body_truncated``. ``since`` is an inclusive lower bound on ``created_at``.

    Rows are ordered ``created_at DESC, id DESC`` — the direction ``fleet_tasks`` pages in,
    with ``id`` breaking ties so a backfilled or imported row sorts by when it happened, not
    by when it was written. ``offset``/``has_more``/``next_offset`` are the continuation
    contract: one probe row past ``limit`` decides ``has_more`` and the next page starts
    exactly after the last delivered row.

    Returns ``None`` when the board is readable but does not hold ``task_id``: an
    explicit id that is not there is a "task not found" fact for the tool layer, never
    an empty page that would read like "the task has no comments".
    """
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("task_id must be a non-empty string")
    page_size = _validate_limit(limit)
    offset_at = _validate_offset(offset)
    since_at = _validate_since(since)
    if not isinstance(include_body, bool):
        raise ValueError("include_body must be a boolean")
    max_chars = _positive_int(body_max_chars, "body_max_chars")
    stamp = _now(read_at)
    with _query_open(
        board, cfg, tmp_root=tmp_root, action="list task comments", prefer=prefer
    ) as read:
        available = set(
            _require_schema(read.conn, "task_comments", _REQUIRED_SCHEMA["task_comments"])
        )
        if not _task_exists(read.conn, task_id):
            return None
        select_parts = ["id", "task_id", "author", "created_at"]
        select_parts.append("body" if "body" in available else "NULL AS body")
        clauses = ["task_id = ?"]
        params: list[Any] = [task_id]
        if since_at is not None:
            clauses.append("created_at >= ?")
            params.append(since_at)
        where = " WHERE " + " AND ".join(clauses)
        hidden_author = _hidden_author_gate(cfg, board)
        author_rows = read.conn.execute(
            f"SELECT author FROM task_comments{where}", params
        ).fetchall()
        total = len(author_rows)
        if hidden_author is not None:
            total -= sum(1 for author in author_rows if hidden_author(author[0]))
        cursor_obj = read.conn.execute(
            f"SELECT {', '.join(select_parts)} FROM task_comments{where} "
            "ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            [*params, page_size + 1, offset_at],
        )
        names = [description[0] for description in cursor_obj.description or ()]
        raws = cursor_obj.fetchall()
        has_more = len(raws) > page_size
        records = [dict(zip(names, raw, strict=False)) for raw in raws[:page_size]]
        rows = [
            _comment_summary_row(
                record,
                include_body=include_body,
                max_chars=max_chars,
                hidden=hidden_author is not None and hidden_author(record.get("author")),
            )
            for record in records
        ]
        revision = _revision(read.conn)
        tier = read.tier
    return ChildRead(
        rows=rows,
        total=total,
        offset=offset_at,
        limit=page_size,
        has_more=has_more,
        next_offset=(offset_at + len(rows)) if has_more else None,
        tier=tier,
        revision=revision,
        read_at=stamp,
    )


def read_task_events(
    board: BoardRef,
    task_id: str | None = None,
    *,
    since: int | None = None,
    limit: int = TASK_CHILD_PAGE_LIMIT,
    offset: int = 0,
    cfg: Config | None = None,
    tmp_root: str | Path | None = None,
    read_at: int | None = None,
    prefer: Literal["ro", "copy"] = "ro",
) -> ChildRead | None:
    """One board's events, newest first, optionally narrowed to one task.

    The raw ``payload`` column is never echoed. Only small scalar fields on
    :data:`_EVENT_PAYLOAD_SCALARS` are emitted, plus :data:`_EVENT_PAYLOAD_TEXT` values
    after :func:`redact_text` and a hard character cap; every other key (arrays, nested
    objects, free text such as ``worker_output``/``last_output``, paths, locks, opaque
    session/request ids) is counted in ``payload_omitted`` and withheld. A payload that
    is not a JSON object is withheld whole (``payload_present: true``,
    ``payload_omitted: 1``) rather than leaked or mistaken for "no payload".

    Ordering and pagination are :func:`read_task_comments`': ``created_at DESC, id DESC``
    and the ``offset``/``has_more``/``next_offset`` continuation contract. ``since`` is
    inclusive; ``task_id`` that is not on the board yields ``None`` for the same reason as
    :func:`read_task_comments`.
    """
    if task_id is not None and (not isinstance(task_id, str) or not task_id.strip()):
        raise ValueError("task_id must be a non-empty string when given")
    page_size = _validate_limit(limit)
    offset_at = _validate_offset(offset)
    since_at = _validate_since(since)
    stamp = _now(read_at)
    with _query_open(
        board, cfg, tmp_root=tmp_root, action="list task events", prefer=prefer
    ) as read:
        available = set(_require_schema(read.conn, "task_events", _REQUIRED_SCHEMA["task_events"]))
        if task_id is not None and not _task_exists(read.conn, task_id):
            return None
        select_parts = ["id", "task_id", "kind", "created_at"]
        select_parts.append("run_id" if "run_id" in available else "NULL AS run_id")
        select_parts.append("payload" if "payload" in available else "NULL AS payload")
        clauses: list[str] = []
        params: list[Any] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if since_at is not None:
            clauses.append("created_at >= ?")
            params.append(since_at)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        total = int(
            read.conn.execute(f"SELECT COUNT(*) FROM task_events{where}", params).fetchone()[0] or 0
        )
        cursor_obj = read.conn.execute(
            f"SELECT {', '.join(select_parts)} FROM task_events{where} "
            "ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            [*params, page_size + 1, offset_at],
        )
        names = [description[0] for description in cursor_obj.description or ()]
        raws = cursor_obj.fetchall()
        has_more = len(raws) > page_size
        rows = [_event_summary_row(dict(zip(names, raw, strict=False))) for raw in raws[:page_size]]
        revision = _revision(read.conn)
        tier = read.tier
    return ChildRead(
        rows=rows,
        total=total,
        offset=offset_at,
        limit=page_size,
        has_more=has_more,
        next_offset=(offset_at + len(rows)) if has_more else None,
        tier=tier,
        revision=revision,
        read_at=stamp,
    )


def _denied_scope(cfg: Config | None, board: BoardRef) -> tuple[ProfileGate, frozenset[str]] | None:
    """The board's denied-profile names, or ``None`` when the caller scoped nothing.

    ``None`` means "no config, no gating": every existing read keeps its old behaviour
    instead of silently fail-closing for callers that never opted into scope.
    """
    if cfg is None:
        return None
    gate = ProfileGate.from_config(cfg)
    denied = gate.denied_in(board.home)
    return (gate, denied) if denied else None


def _hidden_author_gate(cfg: Config | None, board: BoardRef) -> Callable[[Any], bool] | None:
    """Predicate telling whether a comment author collapses to hidden (Q1b C3)."""
    scope = _denied_scope(cfg, board)
    if scope is None:
        return None
    gate, denied = scope
    return lambda author: gate.names_profile(author, denied)


def _comment_summary_row(
    raw: Mapping[str, Any], *, include_body: bool, max_chars: int, hidden: bool = False
) -> dict[str, Any]:
    """One comment row: metadata always, a redacted excerpt only when opted in.

    A comment whose author collapses to hidden is kept as a row — dropping it would make
    the page disagree with its own ``offset`` — but its values fail closed: ``chars`` and
    ``has_body`` are ``None``/``False`` and no body text is ever emitted, because a
    redacted length still tells the reader how much the hidden author wrote (Q1b C3).
    """
    body = raw.get("body")
    text = "" if body is None or hidden else redact_text(str(body))
    clipped = include_body and len(text) > max_chars
    row: dict[str, Any] = {
        "id": raw.get("id"),
        "author": raw.get("author"),
        "created_at": raw.get("created_at"),
        "chars": None if hidden else len(text),
        "has_body": False if hidden else bool(text),
    }
    if include_body:
        row["body"] = None if hidden or body is None else (text[:max_chars] if clipped else text)
        row["body_truncated"] = False if hidden else clipped
    return row


def _event_summary_row(raw: Mapping[str, Any]) -> dict[str, Any]:
    """One event row: identity fields plus allowlisted payload scalars, never the blob."""
    payload = raw.get("payload")
    fields: dict[str, Any] = {}
    omitted = 0
    clipped = False
    if payload is None:
        parsed: dict[str, Any] | None = None
    else:
        try:
            decoded = json.loads(str(payload))
        except (TypeError, ValueError):
            decoded = None
        if not isinstance(decoded, dict):
            parsed = None
            omitted = 1
        else:
            for key, value in decoded.items():
                if key in _EVENT_PAYLOAD_TEXT:
                    if isinstance(value, str):
                        text = redact_text(value)
                        if len(text) > _EVENT_PAYLOAD_TEXT_CHARS:
                            text = text[:_EVENT_PAYLOAD_TEXT_CHARS]
                            clipped = True
                        fields[key] = text
                    elif isinstance(value, (int, float)) and not isinstance(value, bool):
                        fields[key] = value
                    else:
                        omitted += 1
                elif key in _EVENT_PAYLOAD_SCALARS:
                    if isinstance(value, str):
                        text = redact_text(value)
                        if len(text) > _EVENT_PAYLOAD_VALUE_CHARS:
                            text = text[:_EVENT_PAYLOAD_VALUE_CHARS]
                            clipped = True
                        fields[key] = text
                    elif isinstance(value, bool) or isinstance(value, (int, float)):
                        fields[key] = value
                    else:
                        omitted += 1
                else:
                    omitted += 1
            parsed = fields
    actor = None
    for name in ("actor", "by", "author", "claimer", "reviewer", "assignee"):
        candidate = parsed.get(name) if parsed else None
        if isinstance(candidate, str) and candidate:
            actor = candidate
            break
    return {
        "id": raw.get("id"),
        "task_id": raw.get("task_id"),
        "type": raw.get("kind"),
        "actor": actor,
        "run_id": raw.get("run_id"),
        "created_at": raw.get("created_at"),
        "payload": parsed if parsed else None,
        "payload_present": payload is not None,
        "payload_omitted": omitted,
        "payload_truncated": clipped,
    }


# ---------------------------------------------------------------------------
# cursors
# ---------------------------------------------------------------------------


def _fingerprint(filters: Mapping[str, Any]) -> str:
    """Bind a cursor to its board and filters (the session-reader fingerprint idiom)."""
    encoded = json.dumps(dict(filters), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def _b64e(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(dict(payload), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(value: str) -> Any:
    padded = value + "=" * (-len(value) % 4)
    return json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))


def _encode_cursor(
    *,
    kind: str,
    board: BoardRef,
    task_id: str | None,
    anchor: Sequence[Any],
    order: str,
    fingerprint: str,
) -> str:
    return _b64e(
        {
            "v": CURSOR_VERSION,
            "k": kind,
            "h": board.home,
            "b": board.slug,
            "s": task_id,
            "a": list(anchor),
            "d": order,
            "f": fingerprint,
        }
    )


def _decode_cursor(
    cursor: str | None,
    *,
    filters: Mapping[str, Any],
    fingerprint: str,
    kind: str,
    board: BoardRef,
    task_id: str | None,
) -> Any | None:
    if cursor is None:
        return None
    if not isinstance(cursor, str) or not cursor or len(cursor) > _CURSOR_MAX_CHARS:
        raise KanbanError("E_CURSOR_INVALID", "cursor is not a bounded non-empty string")
    try:
        payload = _b64d(cursor)
    except (ValueError, TypeError, UnicodeDecodeError):
        raise KanbanError("E_CURSOR_INVALID", "cursor is not valid base64url JSON") from None
    if not isinstance(payload, dict) or set(payload) != _CURSOR_KEYS:
        raise KanbanError("E_CURSOR_INVALID", "cursor has an unknown shape")
    if payload.get("v") != CURSOR_VERSION:
        raise KanbanError("E_CURSOR_INVALID", "cursor version is not supported")
    if (
        payload.get("k") != kind
        or payload.get("h") != board.home
        or payload.get("b") != board.slug
        or payload.get("s") != task_id
        or payload.get("d") != "desc"
        or payload.get("f") != fingerprint
    ):
        raise KanbanError(
            "E_CURSOR_INVALID",
            "cursor belongs to a different board, task or filter set",
        )
    anchor = payload.get("a")
    if not isinstance(anchor, list) or not anchor:
        raise KanbanError("E_CURSOR_INVALID", "cursor has no keyset anchor")
    if any(isinstance(part, bool) for part in anchor):
        raise KanbanError("E_CURSOR_INVALID", "cursor anchor types are invalid")
    return anchor


def _task_anchor(anchor: Any) -> tuple[int, str]:
    if (
        not isinstance(anchor, list)
        or len(anchor) != 2
        or not isinstance(anchor[0], int)
        or isinstance(anchor[0], bool)
        or not isinstance(anchor[1], str)
        or not anchor[1]
    ):
        raise KanbanError("E_CURSOR_INVALID", "task cursor anchor is malformed")
    return int(anchor[0]), anchor[1]


def _child_anchor(anchor: Any) -> int:
    if (
        not isinstance(anchor, list)
        or len(anchor) != 1
        or not isinstance(anchor[0], int)
        or isinstance(anchor[0], bool)
        or anchor[0] < 0
    ):
        raise KanbanError("E_CURSOR_INVALID", "event/comment cursor anchor is malformed")
    return int(anchor[0])


def _assert_task_anchor(conn: sqlite3.Connection, created_at: int, task_id: str) -> None:
    found = conn.execute("SELECT created_at FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if found is None or _int_or_zero(found[0]) != created_at:
        raise KanbanError(
            "E_CURSOR_INVALID",
            "cursor anchor no longer matches the board; restart pagination",
        )


def _assert_child_anchor(conn: sqlite3.Connection, table: str, row_id: int, task_id: str) -> None:
    if table not in ("task_events", "task_comments"):  # pragma: no cover - internal
        raise ValueError(f"unexpected table {table!r}")
    found = conn.execute(f"SELECT task_id FROM {table} WHERE id = ?", (row_id,)).fetchone()
    if found is None or str(found[0]) != task_id:
        raise KanbanError(
            "E_CURSOR_INVALID",
            "cursor anchor no longer exists in this task's history; restart pagination",
        )


# ---------------------------------------------------------------------------
# schema / connection helpers
# ---------------------------------------------------------------------------


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    """Return a table's column names; an absent table yields ``[]``.

    Unlike :func:`sqlite_ro.columns_of` this deliberately does **not** swallow
    ``sqlite3.Error``: inside :func:`_query_open` a read fault here must map to the
    envelope (lock/I-O → ``E_LOCK_ABSENT_RO_FAIL``, otherwise ``E_PARSE``) instead
    of masquerading as ``E_SCHEMA_MISMATCH``.
    """
    rows = conn.execute("SELECT name FROM pragma_table_info(?)", (table,)).fetchall()
    return [str(row[0]) for row in rows]


def _missing_schema(conn: sqlite3.Connection) -> list[str]:
    missing: list[str] = []
    for table, columns in _REQUIRED_SCHEMA.items():
        present = set(_columns(conn, table))
        if not present:
            missing.append(table)
            continue
        for column in columns:
            if column not in present:
                missing.append(f"{table}.{column}")
    return missing


def _require_schema(conn: sqlite3.Connection, table: str, columns: Sequence[str]) -> list[str]:
    present = _columns(conn, table)
    if not present:
        raise KanbanError("E_SCHEMA_MISMATCH", f"board has no {table} table")
    absent = [column for column in columns if column not in present]
    if absent:
        raise KanbanError(
            "E_SCHEMA_MISMATCH",
            f"{table} is missing required column(s): {', '.join(absent)}",
        )
    return present


def _open(
    board: BoardRef,
    cfg: Config | None,
    *,
    tmp_root: str | Path | None,
    prefer: Literal["ro", "copy"] = "ro",
) -> _OpenBoard:
    return _OpenBoard(board, cfg, tmp_root=tmp_root, prefer=prefer)


class _OpenBoard:
    """Context manager wrapping one :func:`read_db` handle for one call.

    One instance per public call; nothing survives it. The read tier is the caller's
    choice (see the module docstring): ``ro`` keeps the live ``mode=ro`` fast path,
    ``copy`` never opens the live file. No file is created here: the copy tier's temp
    dir is owned and removed by :mod:`sqlite_ro`.
    """

    def __init__(
        self,
        board: BoardRef,
        cfg: Config | None,
        *,
        tmp_root: str | Path | None,
        prefer: Literal["ro", "copy"] = "ro",
    ) -> None:
        self._board = board
        self._cfg = cfg
        self._prefer = prefer
        self._tmp_root = (
            Path(tmp_root)
            if tmp_root is not None
            else Path(tempfile.gettempdir()) / _READ_TMP_PREFIX
        )
        self._read: Any = None

    def __enter__(self) -> Any:
        if not self._board.db_present:
            raise KanbanError(
                "E_NOT_FOUND",
                f"board {self._board.slug!r} has no kanban.db under {self._board.home}",
            )
        max_bytes = self._cfg.poll.copy_small_max_bytes if self._cfg is not None else None
        kwargs: dict[str, Any] = {"tmp_root": self._tmp_root, "prefer": self._prefer}
        if max_bytes is not None:
            kwargs["copy_small_max_bytes"] = max_bytes
        read = read_db(self._board.db_path, **kwargs)
        if not read.ok:
            read.close()
            code = read.code or "E_PARSE"
            if code == "E_PARSE" and _is_lock_text(read.reason):
                code = "E_LOCK_ABSENT_RO_FAIL"
            raise KanbanError(code, f"every read tier failed: {read.reason}")
        self._read = read
        return read

    def __exit__(self, *exc_info: object) -> None:
        if self._read is not None:
            self._read.close()
            self._read = None


def _is_lock_text(reason: str) -> bool:
    lowered = reason.lower()
    return any(
        needle in lowered
        for needle in ("database is locked", "disk i/o error", "unable to open database file")
    )


@contextmanager
def _query_open(
    board: BoardRef,
    cfg: Config | None,
    *,
    tmp_root: str | Path | None,
    action: str,
    prefer: Literal["ro", "copy"] = "ro",
) -> Iterator[Any]:
    """Open one board and map every ``sqlite3.Error`` to :class:`KanbanError`.

    Yields the underlying :class:`sqlite_ro.SqliteRead` (``_OpenBoard.__enter__``'s
    value), not the wrapper, hence ``Any``.

    This is the single boundary for the whole call: connection open, schema probes,
    watermark/count queries, anchor asserts, page SELECTs and ``close()`` all run
    inside it. A handle can open successfully and still fail mid-read (``disk I/O
    error`` on a dying disk, ``database disk image is malformed`` on a torn page);
    those must obey the same §6.7 envelope contract as an open failure rather than
    escaping raw to the MCP layer. Cursor errors (`KanbanError`) pass through
    unchanged.
    """
    try:
        with _open(board, cfg, tmp_root=tmp_root, prefer=prefer) as read:
            yield read
    except KanbanError:
        raise
    except sqlite3.Error as exc:
        raise _query_error(exc, action) from exc


def _query_error(exc: sqlite3.Error, action: str) -> KanbanError:
    """Map a query-time SQLite failure to the envelope's state/code pair.

    Lock-class text keeps the measured lock/absence bucket
    (``E_LOCK_ABSENT_RO_FAIL`` → ``unreachable``). Everything else — a malformed
    page, a corruption report, an unexpected operational fault — is the generic
    ``E_PARSE`` bucket (``unknown``), the same choice the gateway readers make for
    unreadable content; there is no more specific existing code, and inventing one
    would widen :data:`ERROR_STATES`. The SQLite exception text is always quoted in
    the reason so the operator can tell the cases apart.
    """
    code = "E_LOCK_ABSENT_RO_FAIL" if _is_lock_text(str(exc)) else "E_PARSE"
    return KanbanError(code, f"{action} failed: sqlite3 {type(exc).__name__}: {exc}")


def _counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {
        "tasks": _scalar_int(conn, "SELECT COUNT(*) FROM tasks"),
        "events": _scalar_int(conn, "SELECT COUNT(*) FROM task_events"),
        "comments": _scalar_int(conn, "SELECT COUNT(*) FROM task_comments"),
    }


def _counts_by_status(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT lower(trim(status)) AS status, COUNT(*) FROM tasks GROUP BY 1 ORDER BY 1"
    ).fetchall()
    return {str(status): int(count) for status, count in rows if status is not None}


def _last_activity(conn: sqlite3.Connection) -> int | None:
    """Newest ``created_at`` the board records across tasks, events and comments.

    Only tables that exist are consulted, so an older schema reports what it can prove
    instead of failing the snapshot. ``None`` means "successfully read, no timestamp at
    all" (an empty board), never an unreadable board.
    """
    stamps: list[int] = []
    for table in ("tasks", "task_events", "task_comments"):
        if not _columns(conn, table):
            continue
        row = conn.execute(f"SELECT MAX(created_at) FROM {table}").fetchone()
        if row is not None and row[0] is not None:
            stamps.append(int(row[0]))
    return max(stamps) if stamps else None


def _revision(conn: sqlite3.Connection) -> dict[str, Any]:
    """Cheap watermark echoed with every page (DESIGN §6.7.3).

    A caller comparing it between pages learns whether the board moved; the reader
    itself promises ordering, not snapshot isolation.
    """
    return {
        "tasks": _scalar_int(conn, "SELECT COUNT(*) FROM tasks"),
        "tasks_max_created_at": _scalar_int(conn, "SELECT MAX(created_at) FROM tasks"),
        "events_max_id": _scalar_int(conn, "SELECT MAX(id) FROM task_events"),
        "comments_max_id": _scalar_int(conn, "SELECT MAX(id) FROM task_comments"),
    }


def _scalar_int(conn: sqlite3.Connection, sql: str) -> int:
    value = conn.execute(sql).fetchone()[0]
    return _int_or_zero(value)


# ---------------------------------------------------------------------------
# small utilities
# ---------------------------------------------------------------------------


def _normalize_status(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    return text or None


def _kanban_settings(cfg: Config | None) -> KanbanCfg:
    """The effective kanban budgets: ``cfg.kanban``, or the dataclass defaults."""
    return cfg.kanban if cfg is not None else _KANBAN_DEFAULTS


def _int_or_zero(value: Any) -> int:
    """Coerce a SQLite integer-or-None to ``int`` for length fields."""
    if value is None or isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _validate_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit must be an integer")
    if limit < 1 or limit > MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    return limit


def _now(read_at: int | None) -> int:
    import time

    return int(time.time()) if read_at is None else int(read_at)


# ---------------------------------------------------------------------------
# task detail / worker claims (FM-32a.4.2)
# ---------------------------------------------------------------------------


def read_task_detail(
    board: BoardRef,
    task_id: str,
    *,
    cfg: Config | None = None,
    tmp_root: str | Path | None = None,
    read_at: int | None = None,
    body_max_chars: int | None = None,
    prefer: Literal["ro", "copy"] = "ro",
) -> TaskDetail | None:
    """Read one task's detail row, its body *excerpt* and its relation/count metadata.

    ``None`` means the task does not exist on a board that **was** read — the tool layer
    turns that into ``E_NOT_FOUND`` (a named id was asked for; an empty success would
    claim the read happened when the row did not). Text handling matches
    :func:`fetch_task`: ``redact_text`` first, then clip (title to
    :data:`MAX_TITLE_CHARS`, body to ``body_max_chars``/``TASK_DETAIL_BODY_CHARS``), with
    ``*_chars`` reporting the post-redaction length and ``*_truncated`` true only when
    clipping happened.

    ``parents``/``children`` are each capped at :data:`TASK_DETAIL_LINK_LIMIT` distinct
    ids per direction, with ``parents_total``/``children_total`` reporting the full count
    the cap withheld: ``task_links`` is many-to-many, so an unbounded list would put the
    document's size at the mercy of the board's edge count.

    Comment bodies and event payloads are **not** selected: this read returns
    ``comment_count``/``event_count`` numbers only (``None`` when the board has no such
    table), which keeps part 3's opt-in body work out of this tool.
    """
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("task_id must be a non-empty string")
    cap = _positive_int(
        TASK_DETAIL_BODY_CHARS if body_max_chars is None else body_max_chars,
        "body_max_chars",
    )
    stamp = _now(read_at)
    with _query_open(
        board, cfg, tmp_root=tmp_root, action="read task detail", prefer=prefer
    ) as read:
        available = set(_require_schema(read.conn, "tasks", _REQUIRED_SCHEMA["tasks"]))
        scope = _denied_scope(cfg, board)
        select_parts = [
            name if name in available else f"NULL AS {name}" for name in _TASK_LIST_COLUMNS
        ]
        for name in ("title", "body"):
            if name in available:
                select_parts.extend([name, f"length({name}) AS _{name}_chars"])
            else:
                select_parts.extend([f"NULL AS {name}", f"NULL AS _{name}_chars"])
        sql = f"SELECT {', '.join(select_parts)} FROM tasks WHERE id = ? LIMIT 1"
        cursor_obj = read.conn.execute(sql, (task_id,))
        names = [description[0] for description in cursor_obj.description or ()]
        raw = cursor_obj.fetchone()
        if raw is None:
            return None
        raw_row = dict(zip(names, raw, strict=False))
        row = {name: raw_row.get(name) for name in _TASK_LIST_COLUMNS}
        row["id"] = raw_row.get("id")
        row["status"] = _normalize_status(raw_row.get("status"))
        row["status_known"] = row["status"] in KNOWN_TASK_STATUSES
        for name, limit in (("title", MAX_TITLE_CHARS), ("body", cap)):
            value = raw_row.get(name)
            if value is None:
                row[name] = None
                row[f"{name}_chars"] = 0
                row[f"{name}_truncated"] = False
                continue
            text = redact_text(str(value))
            if name == "body" and scope is not None and scope[0].names_only_denied(text, scope[1]):
                # A body whose only named subjects are hidden profiles is unattributable:
                # even an excerpt or a length would describe hidden work (Q1b C3).  Collapse
                # it to *exactly* the absent-body shape — same null field, same zero count —
                # so "hidden body" is not distinguishable from "no body" (no oracle).
                row[name] = None
                row[f"{name}_chars"] = 0
                row[f"{name}_truncated"] = False
                continue
            row[name] = text[:limit]
            row[f"{name}_chars"] = len(text)
            row[f"{name}_truncated"] = len(text) > limit
        row["has_title"] = bool(row["title_chars"])
        row["has_body"] = bool(row["body_chars"])
        # The live tasks table has no ``updated_at``; derive it exactly as the list page
        # does rather than inventing a column Hermes never writes.
        row["updated_at"] = max(
            _int_or_zero(raw_row.get(name))
            for name in ("started_at", "completed_at", "last_heartbeat_at", "created_at")
        ) or raw_row.get("created_at")

        tables = {
            table: set(_columns(read.conn, table))
            for table in ("task_comments", "task_events", "task_links")
        }

        def _count(table: str) -> int | None:
            if not {"id", "task_id"} <= tables[table]:
                return None
            result = read.conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE task_id = ?", (task_id,)
            ).fetchone()
            return int(result[0]) if result is not None else None

        links_available = {"parent_id", "child_id"} <= tables["task_links"]
        comment_count = _count("task_comments")
        if comment_count is not None and scope is not None and "author" in tables["task_comments"]:
            authors = read.conn.execute(
                "SELECT author FROM task_comments WHERE task_id = ?", (task_id,)
            ).fetchall()
            comment_count -= sum(
                1 for (author,) in authors if scope[0].names_profile(author, scope[1])
            )
        parents: list[str] = []
        children: list[str] = []
        parents_total = children_total = 0
        if links_available:
            parents_total = _link_total(read.conn, "parent_id", "child_id", task_id)
            children_total = _link_total(read.conn, "child_id", "parent_id", task_id)
            parents = _link_ids(read.conn, "parent_id", "child_id", task_id)
            children = _link_ids(read.conn, "child_id", "parent_id", task_id)

        return TaskDetail(
            row=row,
            parents=parents,
            children=children,
            links_available=links_available,
            parents_total=parents_total,
            children_total=children_total,
            comment_count=comment_count,
            event_count=_count("task_events"),
            revision=_revision(read.conn),
            tier=read.tier,
            read_at=stamp,
        )


def _link_ids(conn: sqlite3.Connection, column: str, match: str, task_id: str) -> list[str]:
    """One direction's distinct link ids, ordered and capped at ``TASK_DETAIL_LINK_LIMIT``.

    ``column``/``match`` are literal identifiers chosen by the caller (:func:`read_task_detail`),
    never caller input, so the f-string injects no data.
    """
    rows = conn.execute(
        f"SELECT DISTINCT {column} FROM task_links WHERE {match} = ? ORDER BY {column} LIMIT ?",
        (task_id, TASK_DETAIL_LINK_LIMIT),
    )
    return [str(record[0]) for record in rows if record[0] is not None]


def _link_total(conn: sqlite3.Connection, column: str, match: str, task_id: str) -> int:
    """Exact distinct link count in one direction, so a capped list can report the remainder.

    ``NULL`` ids are excluded on purpose: :func:`_link_ids` drops them, and a total that
    counted edges the payload cannot carry would overstate what was withheld.
    """
    row = conn.execute(
        f"SELECT COUNT(DISTINCT {column}) FROM task_links "
        f"WHERE {match} = ? AND {column} IS NOT NULL",
        (task_id,),
    ).fetchone()
    return int(row[0]) if row is not None else 0


def read_workers(
    board: BoardRef,
    *,
    profile: str | None = None,
    profile_denied: bool = False,
    limit: int = TASK_PAGE_LIMIT,
    cfg: Config | None = None,
    tmp_root: str | Path | None = None,
    read_at: int | None = None,
    prefer: Literal["ro", "copy"] = "ro",
) -> WorkerRead:
    """List one board's **open claims** from ``task_runs`` (``fleet_workers``).

    Openness is decided from the columns the board actually has: ``ended_at IS NULL``
    when that column exists (the live schema), else ``status`` not being in
    :data:`TERMINAL_RUN_STATUSES` (an older board), else there is no claim ledger and
    ``basis`` says so with zero rows. Rows are never merged across boards or hosts: this
    function reads exactly one :class:`BoardRef`, and the tool layer keeps one entry per
    ref.

    ``runs_total``/``runs_by_status``/``last_claim_at`` describe the board's whole run
    history so ``last_claim_age_s`` stays answerable when nothing is open — an idle fleet
    is a fact, not a failure. Nothing here asserts a worker is alive: see
    :data:`WORKER_LIVENESS_CAVEAT`.
    """
    page_size = _validate_limit(limit)
    stamp = _now(read_at)
    profile_filter = None if profile is None else str(profile).strip()
    if profile is not None and not profile_filter:
        raise ValueError("profile must be a non-empty string")
    thresholds = cfg.thresholds if cfg is not None else ThresholdsCfg()

    with _query_open(
        board, cfg, tmp_root=tmp_root, action="list worker claims", prefer=prefer
    ) as read:
        run_cols = set(_columns(read.conn, "task_runs"))
        task_cols = set(_columns(read.conn, "tasks"))
        if not run_cols:
            return WorkerRead(
                rows=[],
                runs_total=0,
                runs_by_status={},
                last_claim_at=None,
                basis="board has no task_runs table, so it records no run claims",
                profile_filter=None,
                heartbeat_stale_s=thresholds.heartbeat_stale_s,
                claim_stale_s=thresholds.claim_stale_s,
                tier=read.tier,
                read_at=stamp,
                truncated=False,
                dropped=0,
            )
        if "ended_at" in run_cols:
            open_where = "r.ended_at IS NULL"
            basis = "task_runs.ended_at IS NULL"
            params: list[Any] = []
        elif "status" in run_cols:
            placeholders = ", ".join("?" for _ in TERMINAL_RUN_STATUSES)
            open_where = f"lower(trim(r.status)) NOT IN ({placeholders})"
            basis = "task_runs.status not terminal (no ended_at column)"
            params = sorted(TERMINAL_RUN_STATUSES)
        else:
            return WorkerRead(
                rows=[],
                runs_total=int(
                    read.conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0] or 0
                ),
                runs_by_status={},
                last_claim_at=None,
                basis=(
                    "task_runs exposes neither ended_at nor status, so a claim's "
                    "open/closed state cannot be read"
                ),
                profile_filter=None,
                heartbeat_stale_s=thresholds.heartbeat_stale_s,
                claim_stale_s=thresholds.claim_stale_s,
                tier=read.tier,
                read_at=stamp,
                truncated=False,
                dropped=0,
            )

        stamp_cols = [
            name
            for name in ("last_heartbeat_at", "worker_started_at", "started_at")
            if name in run_cols
        ]
        stamp_sql = ", ".join(f"r.{name}" for name in stamp_cols) if stamp_cols else ""
        # ``coalesce()`` needs at least two arguments in SQLite; with a single timestamp
        # column the bare ``COALESCE(r.started_at)`` raised "wrong number of arguments" and
        # turned a readable board into an E_PARSE. The trailing NULL keeps one argument
        # shape for one-or-many stamp columns alike.
        order_sql = f"COALESCE({stamp_sql}, NULL)" if stamp_sql else "r.id"
        select_parts = ["r.id AS run_id", "r.task_id AS task_id"]
        for name in (
            "profile",
            "step_key",
            "status",
            "claim_lock",
            "claim_expires",
            "worker_pid",
            "worker_started_at",
            "last_heartbeat_at",
            "started_at",
            "outcome",
        ):
            select_parts.append(f"r.{name} AS {name}" if name in run_cols else f"NULL AS {name}")
        join_sql = ""
        if "id" in task_cols:
            join_sql = " LEFT JOIN tasks t ON t.id = r.task_id"
            select_parts.append("t.id AS task_row_id")
            for name in ("status", "assignee"):
                select_parts.append(
                    f"t.{name} AS task_{name}" if name in task_cols else f"NULL AS task_{name}"
                )

        clauses = [open_where]
        if profile_filter is not None and "profile" in run_cols:
            if profile_denied:
                # QA-001: the filter names a profile outside ``sessions.allow_profiles``.
                # It must be answered exactly like a filter that matches nothing: no row
                # can satisfy it and the name never reaches the SQL.  The echo is dropped
                # with it — publishing the caller's string would let a hidden name be told
                # apart from a name that never existed, which is the oracle itself.
                clauses.append("1 = 0")
            else:
                clauses.append("lower(trim(r.profile)) = lower(?)")
                params.append(profile_filter)
        where = " WHERE " + " AND ".join(clauses)
        sql = (
            f"SELECT {', '.join(select_parts)} FROM task_runs r{join_sql}{where} "
            f"ORDER BY {order_sql} DESC, r.id DESC LIMIT ?"
        )
        cursor_obj = read.conn.execute(sql, [*params, page_size + 1])
        names = [description[0] for description in cursor_obj.description or ()]
        raws = cursor_obj.fetchall()
        more = len(raws) > page_size
        delivered = raws[:page_size]
        rows = [
            _worker_row(
                dict(zip(names, raw, strict=False)),
                now=stamp,
                heartbeat_stale_s=thresholds.heartbeat_stale_s,
                claim_stale_s=thresholds.claim_stale_s,
            )
            for raw in delivered
        ]

        runs_total = int(read.conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0] or 0)
        runs_by_status: dict[str, int] = {}
        if "status" in run_cols:
            for status_value, count in read.conn.execute(
                "SELECT lower(trim(status)), COUNT(*) FROM task_runs GROUP BY 1 ORDER BY 1"
            ):
                key = "unknown" if status_value is None else str(status_value)
                runs_by_status[key] = int(count)
        last_claim_at: int | None = None
        if stamp_sql:
            plain = ", ".join(stamp_cols)
            last_claim_at = read.conn.execute(
                f"SELECT MAX(COALESCE({plain}, NULL)) FROM task_runs"
            ).fetchone()[0]

        return WorkerRead(
            rows=rows,
            runs_total=runs_total,
            runs_by_status=runs_by_status,
            last_claim_at=_opt_int(last_claim_at),
            basis=basis,
            profile_filter=(
                profile_filter if "profile" in run_cols and not profile_denied else None
            ),
            heartbeat_stale_s=thresholds.heartbeat_stale_s,
            claim_stale_s=thresholds.claim_stale_s,
            tier=read.tier,
            read_at=stamp,
            truncated=more,
            dropped=len(raws) - len(delivered),
        )


def _worker_row(
    raw: Mapping[str, Any], *, now: int, heartbeat_stale_s: int, claim_stale_s: int
) -> dict[str, Any]:
    """Shape one open ``task_runs`` row into a claim row with ages, never a verdict."""
    started = _opt_int(raw.get("started_at"))
    heartbeat = _opt_int(raw.get("last_heartbeat_at"))
    expires = _opt_int(raw.get("claim_expires"))
    claim_age = None if started is None else max(0, now - started)
    heartbeat_age = None if heartbeat is None else max(0, now - heartbeat)
    return {
        "task_id": raw.get("task_id"),
        "task_status": _normalize_status(raw.get("task_status")),
        "task_assignee": raw.get("task_assignee"),
        # ``profile`` is the run's profile (``NULL`` on the live board for 13 of 39 runs);
        # it is never defaulted to a name the row does not carry.
        "profile": raw.get("profile"),
        "profile_known": raw.get("profile") is not None,
        "run_id": raw.get("run_id"),
        "run_status": _normalize_status(raw.get("status")),
        "run_outcome": raw.get("outcome"),
        "step_key": raw.get("step_key"),
        "claimed_at": started,
        "claimed_at_source": "task_runs.started_at",
        "claim_age_s": claim_age,
        "claim_stale": None if claim_age is None else claim_age > claim_stale_s,
        "worker_pid": _opt_int(raw.get("worker_pid")),
        "worker_started_at": _opt_int(raw.get("worker_started_at")),
        "last_heartbeat_at": heartbeat,
        "heartbeat_age_s": heartbeat_age,
        "heartbeat_stale": (None if heartbeat_age is None else heartbeat_age > heartbeat_stale_s),
        "claim_expires": expires,
        "claim_expired": None if expires is None else expires < now,
        "claim_lock_present": raw.get("claim_lock") is not None,
        "liveness": "claim_open",
        "liveness_proven": False,
    }


def _opt_int(value: Any) -> int | None:
    """SQLite integer-or-``None``; anything unparseable is ``None``, never ``0``."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
