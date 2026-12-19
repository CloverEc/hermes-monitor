"""WAL-safe, read-only SQLite access tiers (DESIGN §3.4).

Every board/state DB is opened through this module, in the order the design fixes:

1. ``backup`` — when a read-only open succeeds (a ``-shm`` sidecar exists, so the
   gateway holds the DB and WAL is readable) **and the file is at most
   ``copy_small_max_bytes``**, we take :meth:`sqlite3.Connection.backup` into a private
   temp file and serve every query from that consistent snapshot. A failure falls back
   to the live ``mode=ro`` handle instead of failing the read. The size gate keeps a
   per-poll backup of a state.db-class file (1 GB+ measured) from writing ~2.2 GB of
   scratch every poll [RV-M1 R-B2-1].
2. ``ro`` — the direct ``mode=ro`` handle, used when (1) was skipped by the size gate or
   could not produce a backup.
3. ``copy`` — no ``-shm`` and the file is small (kanban.db class): copy ``db`` +
   ``-wal`` (+ ``-shm`` if present) in one tight ``scandir`` window into a temp dir
   unique per ``(pid, monotonic)`` and open the copy read-write, SELECT-only. The
   documented cost is at most one checkpoint of staleness.
4. ``unreachable`` — no ``-shm`` and the file is large (state.db class): **never
   copy**, report ``E_LOCK_ABSENT_RO_FAIL``.

The module never opens a DB read-write in place, never runs DDL/DML, and deletes
every temp artifact on close. Temp dirs live only under the caller-provided
``tmp_root``; :func:`sweep_stale_temp_dirs` cleans up dirs left by a crash.
"""

from __future__ import annotations

import errno
import os
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from . import ERROR_STATES

__all__ = [
    "COPY_TIER_REASON",
    "DEFAULT_COPY_SMALL_MAX_BYTES",
    "TEMP_DIR_PREFIX",
    "SqliteRead",
    "columns_of",
    "read_db",
    "sweep_stale_temp_dirs",
    "table_has",
]

#: DESIGN §3.4 tier-3 boundary: kanban.db-class files may be copied; state.db-class
#: files (1 GB+ measured) may not.
DEFAULT_COPY_SMALL_MAX_BYTES: Final = 33_554_432

#: Prefix that marks a directory as ours, so the startup sweep can never delete a
#: caller's unrelated temp data.
TEMP_DIR_PREFIX: Final = "fleetwatch-sqlite-"

#: Staleness note attached to tier-3 reads (DESIGN §3.4).
COPY_TIER_REASON: Final = "copy tier: WAL copy may be at most one checkpoint behind"

#: Upper bound on a single open/lock wait. Monitoring must not hang on a busy DB.
SQLITE_TIMEOUT_S: Final = 1.0

SqliteTier = Literal["backup", "ro", "copy", "unreachable"]


@dataclass
class SqliteRead:
    """Result of :func:`read_db`; a context manager around the opened handle.

    Unpacks as ``conn, tier, temp_dir, reason`` for callers that prefer tuple form::

        with read_db(path, tmp_root=tmp) as db:
            if db.ok:
                db.conn.execute("SELECT 1")

    ``conn`` is ``None`` and ``tier == "unreachable"`` when no safe read was possible;
    ``code`` is then one of the DESIGN §3.3 codes, ready for an envelope.
    """

    path: Path
    tier: SqliteTier
    conn: sqlite3.Connection | None
    temp_dir: Path | None
    reason: str
    code: str | None = None

    @property
    def ok(self) -> bool:
        """True when a queried handle is available (any tier but ``unreachable``)."""
        return self.tier != "unreachable" and self.conn is not None

    @property
    def state(self) -> str:
        """The DESIGN §3.3 envelope state implied by ``code`` (``ok`` when clean).

        ``E_NOT_FOUND``/``E_LOCK_ABSENT_RO_FAIL``-style codes mean ``unreachable``;
        ``E_PARSE`` means ``unknown`` — callers must not hard-code one of the two.
        """
        if self.code is None:
            return "ok"
        return ERROR_STATES[self.code][0]

    def __enter__(self) -> SqliteRead:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def __iter__(self) -> Iterator[Any]:
        yield self.conn
        yield self.tier
        yield self.temp_dir
        yield self.reason

    def close(self) -> None:
        """Close the connection and remove temp artifacts (idempotent)."""
        if self.conn is not None:
            try:
                self.conn.close()
            finally:
                self.conn = None
        if self.temp_dir is not None:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
            self.temp_dir = None


def read_db(
    path: str | os.PathLike[str],
    *,
    tmp_root: str | os.PathLike[str],
    copy_small_max_bytes: int = DEFAULT_COPY_SMALL_MAX_BYTES,
    prefer: Literal["auto", "ro", "copy"] = "auto",
) -> SqliteRead:
    """Open ``path`` under the DESIGN §3.4 tier ladder.

    Args:
        path: Database file to read (never written).
        tmp_root: Caller-owned directory for private temp copies (created if absent).
        copy_small_max_bytes: Files larger than this are never copied (tier 4).
        prefer: ``"auto"`` (default) keeps the historical ladder. ``"ro"`` (M3.2,
            DESIGN §6.7.3) prefers the direct ``mode=ro`` handle when a ``-wal``
            sidecar proves a live writer, and otherwise reads the private copy tier
            directly. It never opens read-write in place and never changes the
            no-write guarantee; a failed ``mode=ro`` attempt falls back to the
            standard ladder. ``"copy"`` (FM-32a.4.1 rework) never opens the live
            file at all — not even a read-only handle, which SQLite may back with a
            ``-shm`` it creates in the board directory — and serves the read from
            the private copy of the db + ``-wal`` trio, so no sidecar appears next
            to the caller's database. A file above ``copy_small_max_bytes`` is
            ``unreachable`` / ``E_LOCK_ABSENT_RO_FAIL`` rather than copied.

    Returns:
        A :class:`SqliteRead`; use it as a context manager so temp files are removed.
    """
    db = Path(path)
    root = Path(tmp_root)

    #: Missing / non-regular / non-SQLite paths are *not* parse faults (DESIGN §3.3,
    #: RV-M1 R-B2-2): ``E_NOT_FOUND`` + ``unreachable`` says "nothing to read here",
    #: which is what a caller has to distinguish from a readable file with a bad schema.
    if not db.exists():
        return _unreachable(db, "E_NOT_FOUND", f"database not found: {db}", None)
    if not db.is_file():
        return _unreachable(db, "E_NOT_FOUND", f"not a regular file: {db}", None)
    if not os.access(db, os.R_OK):
        return _unreachable(db, "E_AUTH_DENIED", f"database is not readable: {db}", None)

    try:
        size = db.stat().st_size
    except OSError as exc:
        return _unreachable(db, _code_for_error(exc), f"stat failed: {exc}", None)
    if size and not _has_sqlite_header(db):
        return _unreachable(
            db, "E_NOT_FOUND", f"not a SQLite database (bad magic header): {db}", None
        )

    shm = _sidecar(db, "-shm")
    live_wal = _sidecar(db, "-wal").exists()
    first_ro_error: str | None = None
    if prefer == "copy":
        #: FM-32a.4.1: a read that must not touch the board directory at all. A
        #: ``mode=ro`` handle on a WAL database is allowed to create the ``-shm``
        #: sidecar itself, which is exactly what these callers promise not to do;
        #: the copy tier copies db + ``-wal`` (and ``-shm`` when present) into a
        #: private temp dir instead and opens only the copy.
        if size > copy_small_max_bytes:
            return _unreachable(
                db,
                "E_LOCK_ABSENT_RO_FAIL",
                f"prefer=copy: file is {size} bytes (> {copy_small_max_bytes}); "
                "refusing to copy a state.db-class file",
                "copy",
            )
        return _copy_tier(db, root)
    if prefer == "ro":
        #: M3.2 (DESIGN §6.7.3): the kanban keyset reader wants one short direct read
        #: per page, not a per-page backup. A ``-wal`` sidecar is the measured proof
        #: that a writer holds the DB and the WAL is readable. No ``-wal`` means the
        #: board is quiescent, where a bare ``mode=ro`` open is known to fail with
        #: SQLITE_CANTOPEN; go straight to the private copy tier instead.
        if live_wal:
            try:
                src = _open_ro(db)
            except sqlite3.Error as exc:
                # Fall through to the auto ladder: it may still reach the copy tier.
                first_ro_error = f"{exc}"
            else:
                return SqliteRead(
                    path=db,
                    tier="ro",
                    conn=src,
                    temp_dir=None,
                    reason=(
                        "direct mode=ro (-wal present; prefer=ro); SQLite may create "
                        "the -shm sidecar itself"
                    ),
                )
        elif size > copy_small_max_bytes:
            return _unreachable(
                db,
                "E_LOCK_ABSENT_RO_FAIL",
                f"prefer=ro: -wal absent and file is {size} bytes "
                f"(> {copy_small_max_bytes}); refusing to copy a state.db-class file",
                "copy",
            )
        else:
            return _copy_tier(db, root)
    if shm.exists():
        try:
            src = _open_ro(db)
        except sqlite3.Error as exc:
            detail = f"mode=ro open failed: {exc}"
            if first_ro_error is not None:
                detail += f" (prefer=ro attempt: {first_ro_error})"
            return _unreachable(db, _code_for_open_error(exc), detail, "ro")
        # Size gate (DESIGN §3.4 tier 1, RV-M1 R-B2-1): a per-poll full-DB backup of a
        # state.db-class file wrote ~2.2 GB on the live host. Only kanban-class files are
        # backed up; anything larger is read straight off the live ``mode=ro`` handle,
        # which is safe precisely because ``-shm`` proves the writer holds the DB.
        if size <= copy_small_max_bytes:
            backed_up = _backup_into(src, root)
            if backed_up is not None:
                conn, temp_dir = backed_up
                return SqliteRead(
                    path=db,
                    tier="backup",
                    conn=conn,
                    temp_dir=temp_dir,
                    reason="consistent Connection.backup() snapshot",
                )
        return SqliteRead(
            path=db,
            tier="ro",
            conn=src,
            temp_dir=None,
            reason=(
                "mode=ro handle (-shm present; "
                + (
                    "backup unavailable"
                    if size <= copy_small_max_bytes
                    else f"db is {size} bytes > copy_small_max_bytes {copy_small_max_bytes}, "
                    "backup skipped"
                )
                + ")"
            ),
        )

    if size > copy_small_max_bytes:
        return _unreachable(
            db,
            "E_LOCK_ABSENT_RO_FAIL",
            f"gateway not holding {db.name}; -shm absent and file is {size} bytes "
            f"(> {copy_small_max_bytes}); refusing to copy a state.db-class file",
            "copy",
        )
    return _copy_tier(db, root)


def table_has(conn: sqlite3.Connection, table: str, cols: Sequence[str] = ()) -> bool:
    """Feature-detect a table (and optionally every column) via ``pragma_table_info``.

    Returns ``False`` when the table is absent or any requested column is missing.
    """
    present = columns_of(conn, table)
    if not present:
        return False
    return all(col in present for col in cols)


def columns_of(conn: sqlite3.Connection, table: str) -> list[str]:
    """Return a table's column names, or ``[]`` when it does not exist."""
    try:
        rows = conn.execute("SELECT name FROM pragma_table_info(?)", (table,)).fetchall()
    except sqlite3.Error:
        return []
    return [str(row[0]) for row in rows]


def sweep_stale_temp_dirs(tmp_root: str | os.PathLike[str], max_age_s: float = 900.0) -> int:
    """Remove our temp dirs under ``tmp_root`` older than ``max_age_s``.

    Returns the number of directories removed. Safe to call at startup: only
    ``fleetwatch-sqlite-*`` directories are candidates, never caller data.
    """
    root = Path(tmp_root)
    if not root.is_dir():
        return 0
    cutoff = time.time() - max_age_s
    removed = 0
    try:
        entries = list(os.scandir(root))
    except OSError:
        return 0
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            if not entry.name.startswith(TEMP_DIR_PREFIX):
                continue
            if entry.stat(follow_symlinks=False).st_mtime > cutoff:
                continue
            shutil.rmtree(entry.path, ignore_errors=True)
            removed += 1
        except OSError:
            continue
    return removed


def _unreachable(db: Path, code: str, reason: str, rung: str | None) -> SqliteRead:
    suffix = f" (rung: {rung})" if rung else ""
    return SqliteRead(
        path=db,
        tier="unreachable",
        conn=None,
        temp_dir=None,
        reason=f"{reason}{suffix}",
        code=code,
    )


def _sidecar(db: Path, suffix: str) -> Path:
    return db.with_name(db.name + suffix)


def _open_ro(db: Path) -> sqlite3.Connection:
    uri = db.resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT_S)


def _new_temp_dir(tmp_root: Path) -> Path:
    """Create a private dir unique per ``(pid, monotonic)`` under ``tmp_root``."""
    tmp_root.mkdir(parents=True, exist_ok=True)
    prefix = f"{TEMP_DIR_PREFIX}{os.getpid()}-{time.monotonic_ns()}-"
    return Path(tempfile.mkdtemp(prefix=prefix, dir=str(tmp_root)))


def _backup_into(src: sqlite3.Connection, tmp_root: Path) -> tuple[sqlite3.Connection, Path] | None:
    """Backup ``src`` into a temp file and return ``(dest_conn, temp_dir)``.

    On any failure the temp dir is removed, ``src`` is left open, and ``None`` is
    returned so the caller can fall back to the direct read-only handle.
    """
    try:
        dest_dir = _new_temp_dir(tmp_root)
    except OSError:
        return None
    dest = sqlite3.connect(str(dest_dir / "backup.db"), timeout=SQLITE_TIMEOUT_S)
    try:
        src.backup(dest)
    except (sqlite3.Error, OSError):
        dest.close()
        shutil.rmtree(dest_dir, ignore_errors=True)
        return None
    src.close()
    return dest, dest_dir


def _copy_tier(db: Path, tmp_root: Path) -> SqliteRead:
    """Tier 3: copy the small DB trio into a temp dir and open the copy."""
    try:
        dest_dir = _new_temp_dir(tmp_root)
    except OSError as exc:
        return _unreachable(db, _code_for_error(exc), f"temp dir creation failed: {exc}", "copy")

    try:
        for name in _sidecar_names(db):
            shutil.copy2(db.parent / name, dest_dir / name)
        conn = sqlite3.connect(str(dest_dir / db.name), timeout=SQLITE_TIMEOUT_S)
    except OSError as exc:
        shutil.rmtree(dest_dir, ignore_errors=True)
        return _unreachable(db, _code_for_error(exc), f"copy tier failed: {exc}", "copy")
    except sqlite3.Error as exc:
        shutil.rmtree(dest_dir, ignore_errors=True)
        return _unreachable(db, _code_for_open_error(exc), f"copy tier open failed: {exc}", "copy")

    return SqliteRead(
        path=db,
        tier="copy",
        conn=conn,
        temp_dir=dest_dir,
        reason=COPY_TIER_REASON,
    )


def _sidecar_names(db: Path) -> list[str]:
    """One ``scandir`` window listing the DB file and its WAL sidecars, base first."""
    wanted = (db.name, db.name + "-wal", db.name + "-shm")
    present: set[str] = set()
    with os.scandir(db.parent) as entries:
        for entry in entries:
            if entry.name in wanted and entry.is_file():
                present.add(entry.name)
    if db.name not in present:
        raise FileNotFoundError(str(db))
    return [name for name in wanted if name in present]


#: Every SQLite database (including a 0-byte one created by ``sqlite3``) starts with this.
SQLITE_MAGIC: Final = b"SQLite format 3\x00"


def _has_sqlite_header(db: Path) -> bool:
    """True when ``db`` starts with the SQLite magic string (DESIGN §3.3 R-B2-2)."""
    try:
        with open(db, "rb") as handle:
            return handle.read(len(SQLITE_MAGIC)) == SQLITE_MAGIC
    except OSError:
        return False


def _code_for_error(exc: BaseException) -> str:
    if isinstance(exc, FileNotFoundError):
        return "E_NOT_FOUND"
    if isinstance(exc, PermissionError):
        return "E_AUTH_DENIED"
    if isinstance(exc, OSError):
        if exc.errno == errno.ENOENT:
            return "E_NOT_FOUND"
        if exc.errno in (errno.EACCES, errno.EPERM):
            return "E_AUTH_DENIED"
    return "E_PARSE"


def _code_for_open_error(exc: BaseException) -> str:
    """Map an ``open`` failure to the design's lock/absence bucket (DESIGN §6.7.4).

    A rollback-journal exclusive writer surfaces as **both** ``database is locked``
    and ``disk I/O error``; a quiescent WAL board can surface as ``unable to open
    database file`` (SQLITE_CANTOPEN). All three mean "no safe read right now", never
    a parse fault or an empty board.
    """
    message = str(exc).lower()
    for needle in ("database is locked", "disk i/o error", "unable to open database file"):
        if needle in message:
            return "E_LOCK_ABSENT_RO_FAIL"
    return _code_for_error(exc)
